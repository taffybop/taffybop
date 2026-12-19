"""Explicit local administration; never invoked on API import or startup."""

import argparse
import json
from hashlib import sha256
import os
from pathlib import Path
from uuid import UUID

import psycopg

from app.product.database import Database, MigrationError
from app.product.quotas import QuotaError, QuotaPlan, assign_plan, register_plan, usage_summary
from app.product.storage import ArtifactStorageError


def main() -> None:
    parser = argparse.ArgumentParser(description="TaffyBop product database administration")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="Apply checksum-verified product migrations")
    sub.add_parser("status", help="Read content-free job, lease and cleanup aggregates")
    registration = sub.add_parser("plan-register", help="Register an immutable customer plan version from JSON")
    registration.add_argument("--file", type=Path, required=True)
    assignment = sub.add_parser("plan-assign", help="Assign an existing plan to a server principal")
    assignment.add_argument("--owner", required=True)
    assignment.add_argument("--plan", required=True)
    assignment.add_argument("--version", type=int, required=True)
    usage = sub.add_parser("usage", help="Read customer balances; these are not provider credits")
    usage.add_argument("--owner", required=True)
    reconciliation = sub.add_parser("reconcile-submission", help="Attach an independently verified existing provider job ID; never resubmit")
    reconciliation.add_argument("--job", type=UUID, required=True)
    reconciliation.add_argument("--provider-job", required=True)
    reconciliation.add_argument("--evidence-file", type=Path, required=True)
    reconciliation.add_argument("--operator-reference", required=True)
    resource_registration = sub.add_parser("resource-register", help="Register an immutable storage/template/retention policy")
    resource_registration.add_argument("--file", type=Path, required=True)
    resource_assignment = sub.add_parser("resource-assign", help="Assign a resource policy to a server principal")
    resource_assignment.add_argument("--owner", required=True)
    resource_assignment.add_argument("--policy", required=True)
    resource_assignment.add_argument("--version", type=int, required=True)
    for command in ("retention-sweep", "deletions-reapply", "orphans-collect"):
        cleanup = sub.add_parser(command, help="Run explicit bounded private storage maintenance")
        cleanup.add_argument("--limit", type=int, default=100)
        if command == "orphans-collect":
            cleanup.add_argument("--min-age-seconds", type=int, default=3600)
    for command in ("deletions-export", "deletions-import"):
        manifest = sub.add_parser(command, help="Preserve independent revocations across backups and restores")
        manifest.add_argument("--file", type=Path, required=True)
    args = parser.parse_args()
    dsn = os.environ.get("TAFFYBOP_DATABASE_URL")
    if not dsn:
        parser.exit(2, "Set server-side TAFFYBOP_DATABASE_URL before administration.\n")
    try:
        database = Database.from_env(for_migrations=args.command == "migrate")
        if args.command == "migrate":
            applied = database.migrate()
            print(f"Applied {len(applied)} product migration(s).")
        elif args.command == "status":
            from app.product.operations import operational_summary
            print(json.dumps(operational_summary(database), indent=2))
        elif args.command == "plan-register":
            if args.file.stat().st_size > 64 * 1024:
                raise ValueError()
            plan = QuotaPlan.model_validate_json(args.file.read_bytes())
            register_plan(database, plan)
            print(f"Registered customer plan {plan.plan_id} version {plan.version}.")
        elif args.command == "plan-assign":
            assign_plan(database, args.owner, args.plan, args.version)
            print("Assigned customer plan; existing grants and reservations were preserved.")
        elif args.command == "usage":
            print(json.dumps(usage_summary(database, args.owner), indent=2))
        elif args.command == "reconcile-submission":
            from app.product.reconciliation import attach_provider_identity
            from app.product.repository import ProductRepository
            from app.product.storage_configuration import create_artifact_store
            root = Path(os.environ.get("TAFFYBOP_ARTIFACT_ROOT", ""))
            if not root.is_absolute() or not 1 <= args.evidence_file.stat().st_size <= 2 * 1024 * 1024:
                raise ValueError()
            job = attach_provider_identity(ProductRepository(database, create_artifact_store(root)), args.job,
                provider_job_id=args.provider_job, evidence_sha256=sha256(args.evidence_file.read_bytes()).hexdigest(),
                operator_reference=args.operator_reference)
            print(f"Reconciled existing submission: {job.status}; capacity remains reserved for polling.")
        elif args.command == "resource-register":
            from app.product.retention import ResourcePolicy, register_resource_policy
            if args.file.stat().st_size > 64 * 1024:
                raise ValueError()
            register_resource_policy(database, ResourcePolicy.model_validate_json(args.file.read_bytes()))
            print("Registered immutable resource policy.")
        elif args.command == "resource-assign":
            from app.product.retention import assign_resource_policy
            assign_resource_policy(database, args.owner, args.policy, args.version)
            print("Assigned resource policy; existing deletion records remain in force.")
        else:
            from app.product.retention import LocalDeletionLedger, RetentionManager, bind_deletion_ledger
            from app.product.repository import ProductRepository
            from app.product.storage_configuration import create_artifact_store
            root = Path(os.environ.get("TAFFYBOP_ARTIFACT_ROOT", ""))
            ledger_root = Path(os.environ.get("TAFFYBOP_DELETION_LEDGER_ROOT", ""))
            if not root.is_absolute() or not ledger_root.is_absolute():
                raise ValueError()
            ledger = LocalDeletionLedger(ledger_root)
            if args.command == "deletions-import":
                imported = ledger.import_manifest(args.file)
                bind_deletion_ledger(database, ledger)
                print(json.dumps({"imported": imported}))
            elif args.command == "deletions-export":
                bind_deletion_ledger(database, ledger)
                print(json.dumps({"exported": ledger.export_manifest(args.file)}))
            else:
                manager = RetentionManager(ProductRepository(database, create_artifact_store(root), deletion_ledger=ledger))
                if args.command == "retention-sweep":
                    print(json.dumps(manager.sweep(limit=args.limit)))
                elif args.command == "deletions-reapply":
                    print(json.dumps(manager.reapply_deletions(limit=args.limit)))
                elif args.command == "orphans-collect":
                    print(json.dumps(manager.collect_orphans(min_age_seconds=args.min_age_seconds, limit=args.limit)))
    except (ValueError, LookupError, QuotaError):
        parser.exit(2, "Invalid or conflicting product administration request.\n")
    except (psycopg.Error, MigrationError, OSError, ArtifactStorageError):
        # DSN/driver details may contain secrets; do not print the exception.
        parser.exit(1, "Product administration failed; inspect private configuration and migration checksums.\n")


if __name__ == "__main__":
    main()
