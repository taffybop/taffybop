"""Offline preparation and explicit, finite execution of a comparison campaign."""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
import json
import os
from pathlib import Path

from app.benchmark.contracts import canonical_hash, validate_manifest
from app.benchmark.providers import build_request, reserved_cost, strict_json
from app.benchmark.runner import ComparisonRunner, attempt_id_for, execution_policy_sha256
from app.benchmark.scoring import score_campaign


def offline_plan(campaign: dict, base_dir: Path) -> dict:
    """Inspect all fixed inputs without credentials, authorization or network."""
    validate_manifest(campaign, base_dir)
    requests = []
    for case in campaign["cases"]:
        for model in campaign["models"]:
            for stage in campaign["stages"]:
                if stage["id"] == "parsed_extract":
                    continue  # its full input is only known after a real parse
                try:
                    prepared = build_request(campaign, case, model, stage, 0, base_dir)
                    requests.append({"case_id": case["id"], "model_id": model["id"],
                                     "stage": stage["id"], "status": "ready",
                                     "input_sha256": prepared.input_sha256,
                                     "request_sha256": prepared.request_sha256,
                                     "input_token_upper_bound": prepared.input_token_upper_bound,
                                     "reserved_usd": str(prepared.reserved_usd)})
                except ValueError as exc:
                    requests.append({"case_id": case["id"], "model_id": model["id"],
                                     "stage": stage["id"], "status": "blocked", "error": str(exc)})
    count = len(campaign["cases"]) * campaign["repetitions"]
    cost = sum((reserved_cost(m, s) * count for m in campaign["models"]
                for s in campaign["stages"]), Decimal(0))
    return {
        "schema_version": "taffybop-comparison-plan/1",
        "campaign_sha256": canonical_hash(campaign), "campaign_id": campaign["campaign_id"],
        "execution_policy_sha256": execution_policy_sha256(),
        "cases": len(campaign["cases"]),
        "independent_parents": len({c["parent_id"] for c in campaign["cases"]}),
        "pages": sum(len(c["page_images"]) for c in campaign["cases"]),
        "planned_slots": campaign["max_attempts"], "max_reserved_usd": str(cost),
        "proposed_budget_usd": campaign["max_estimated_usd"],
        "fixed_requests": requests,
        "fixed_requests_ready": all(r["status"] == "ready" for r in requests),
        "dependent_inputs_require_admission_after_parse": True,
        "gold_review_status": {c["id"]: c["gold_review_status"] for c in campaign["cases"]},
        "approved_for_live": False, "provider_invoice_guarantee": False,
    }


async def run_sequence(runner: ComparisonRunner, split: str) -> dict:
    """Resume unattempted slots only, sequentially; never resubmit a known slot."""
    before = runner.summary()
    if before["unknown_attempts"] or before["halted_reason"]:
        return {"status": "halted", "reason": "unresolved_previous_attempt", "summary": before}
    existing = {a["attempt_id"] for a in runner.observations()["attempts"]}
    campaign = runner.campaign
    for repeat in range(campaign["repetitions"]):
        for index, case in enumerate(campaign["cases"]):
            if split != "all" and case["split"] != split:
                continue
            # Alternate model order to avoid always measuring one provider first.
            models = campaign["models"][::1 if (repeat + index) % 2 == 0 else -1]
            for stage in ("control_extract", "vision_parse", "parsed_extract"):
                for model in models:
                    slot = attempt_id_for(runner.campaign_sha256, case["id"], model["id"], stage, repeat)
                    if slot in existing:
                        continue
                    result = await runner.run_slot(case["id"], model["id"], stage, repeat,
                                                   environ=os.environ)
                    existing.add(slot)
                    summary = runner.summary()
                    if result["status"] == "unknown" or summary["halted_reason"]:
                        return {"status": "halted", "reason": "uncertain_or_over_limit_attempt",
                                "attempt_id": result["attempt_id"], "summary": summary}
    return {"status": "requested_slots_recorded", "summary": runner.summary()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", help="Offline hash, payload and budget checks; never dispatches")
    score = sub.add_parser("score", help="Score supplied observations or an explicitly empty campaign")
    score.add_argument("--observations", type=Path)
    for command in ("status", "observations", "register", "run-slot", "run-sequence"):
        action = sub.add_parser(command)
        action.add_argument("--ledger", type=Path, required=True)
        if command == "register":
            action.add_argument("--authorization", type=Path, required=True)
            action.add_argument("--evidence", type=Path, required=True)
        elif command == "run-slot":
            action.add_argument("--case", required=True)
            action.add_argument("--model", required=True)
            action.add_argument("--stage", choices=("control_extract", "vision_parse", "parsed_extract"), required=True)
            action.add_argument("--repeat", type=int, required=True, help="Zero-based repeat index")
        elif command == "run-sequence":
            action.add_argument("--split", choices=("development", "holdout", "all"), default="development")
    args = parser.parse_args(argv)
    try:
        campaign = strict_json(args.manifest.read_bytes())
        base_dir = args.manifest.resolve().parent
        validate_manifest(campaign, base_dir)
        if args.command == "plan":
            result = offline_plan(campaign, base_dir)
        elif args.command == "score":
            observations = strict_json(args.observations.read_bytes()) if args.observations else {
                "schema_version": "taffybop-comparison-observations/1",
                "campaign_sha256": canonical_hash(campaign), "attempts": []}
            result = score_campaign(campaign, observations, base_dir=base_dir)
        else:
            runner = ComparisonRunner(campaign, base_dir, args.ledger)
            if args.command == "register":
                result = runner.register_authorization(strict_json(args.authorization.read_bytes()),
                                                       evidence=args.evidence.read_bytes())
            elif args.command == "status":
                result = runner.summary()
            elif args.command == "observations":
                result = runner.observations()
            elif args.command == "run-sequence":
                result = asyncio.run(run_sequence(runner, args.split))
            else:
                attempt = asyncio.run(runner.run_slot(args.case, args.model, args.stage, args.repeat))
                result = {key: attempt.get(key) for key in
                          ("attempt_id", "status", "error_code", "latency_ms", "estimated_usd")}
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
        return 0
    except (ValueError, OSError) as exc:
        # Errors are deliberately bounded; never serialize provider requests or keys.
        print(json.dumps({"status": "blocked", "reason": str(exc)[:240]}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
