"""Separate one-attempt extraction dispatch; expired/uncertain work is not retried."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from app.product.database import Database
from app.product.extraction_allowance import (
    ExtractionAllowance, extraction_allowance_summary, register_extraction_allowance,
)
from app.product.extraction_provider import (
    ExtractionConfiguration, ExtractionProviderError, JSONChatExtractionProvider,
)
from app.product.extraction_repository import ExtractionRepository, StaleExtractionClaim
from app.product.repository import ProductRepository, ResourceNotFound
from app.product.retention import LocalDeletionLedger
from app.product.storage_configuration import create_artifact_store


class ExtractionWorker:
    def __init__(self, repository: ExtractionRepository, provider, *, provider_factory=None):
        self.repository, self.provider = repository, provider
        self.provider_factory=provider_factory

    async def tick(self):
        claim = self.repository.claim()
        if claim is None:
            return None
        try:
            parsed, schema = self.repository.inputs(claim)
        except ResourceNotFound:
            return self.repository.fail(claim, "source_unavailable")
        observation = None
        try:
            provider=self.provider_factory(claim,parsed,schema) if self.provider_factory else self.provider
            observation = await provider.extract(parsed, schema, claim.run.settings)
            return self.repository.complete(claim, observation)
        except ExtractionProviderError as exc:
            if exc.ambiguous:
                return self.repository.unknown(claim, exc.code, raw=exc.raw, diagnostic_code=exc.diagnostic_code)
            return self.repository.fail(claim, exc.code)
        except StaleExtractionClaim:
            # Lease expiry never proves the upstream operation stopped. The
            # next claim pass records uncertainty and retains account capacity.
            return None
        except Exception:
            # Transport extensions and persistence errors may happen after an
            # accepted model call. Never turn this into another billable call.
            return self.repository.unknown(claim, "extraction_dispatch_uncertain",
                raw=observation.raw if observation is not None else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Separate TaffyBop extraction worker")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Validate local configuration without provider I/O")
    group.add_argument("--run-once", action="store_true", help="Process at most one qualified extraction")
    group.add_argument("--register-allowance", metavar="FILE", help="Register one immutable finite local envelope; never dispatch")
    group.add_argument("--register-transport", metavar="FILE", help="Register reviewed exact transport authority; never dispatch")
    group.add_argument("--check-transport", metavar="FILE", help="Inspect registered authority; never dispatch")
    parser.add_argument("--allowance", metavar="FILE", help="Exact finite envelope for preflight or dispatch")
    parser.add_argument("--authorization", metavar="FILE", help="Registered private transport authority for --run-once")
    parser.add_argument("--authorization-evidence", metavar="FILE", help="Explicit reviewed decision evidence for transport registration")
    args = parser.parse_args(argv)
    if args.authorization and not args.run_once:parser.error("--authorization belongs to --run-once")
    if args.authorization_evidence and not args.register_transport:parser.error("Evidence belongs to --register-transport")
    if args.register_transport and not args.authorization_evidence:parser.error("Transport registration requires explicit decision evidence")
    if args.allowance and (args.authorization or args.register_transport or args.check_transport):
        parser.error("Transport authority selects its already registered allowance")
    authority_file=args.authorization or args.register_transport or args.check_transport
    if authority_file:
        try:
            from app.product.extraction_qualification import (ExtractionTransportAuthorization,register_extraction_transport,
                extraction_transport_summary,run_qualified_extraction)
            def bounded(path,limit):
                with Path(path).open("rb") as stream:data=stream.read(limit+1)
                if not data or len(data)>limit:raise ValueError()
                return data
            authority=ExtractionTransportAuthorization.model_validate_json(bounded(authority_file,65536))
            dsn=os.environ.get("TAFFYBOP_DATABASE_URL","")
            if not dsn:raise ValueError()
            database=Database.from_env()
            if args.register_transport:
                register_extraction_transport(database,authority,authorization_evidence=bounded(args.authorization_evidence,2*1024*1024))
            if args.register_transport or args.check_transport:
                print(json.dumps(extraction_transport_summary(database,authority),sort_keys=True));return 0
            result=asyncio.run(run_qualified_extraction(database,Path(os.environ.get("TAFFYBOP_ARTIFACT_ROOT","")),
                Path(os.environ.get("TAFFYBOP_DELETION_LEDGER_ROOT","")),authority))
            print("No extraction was available." if result is None else "Extraction state: "+result.status)
            return 0
        except Exception:
            print("Qualified extraction failed; inspect private authority, configuration and durable attempt state.")
            return 2
    allowance = None
    if args.register_allowance or args.allowance:
        try:
            data = Path(args.register_allowance or args.allowance).read_bytes()
            if len(data) > 65536:
                raise ValueError()
            allowance = ExtractionAllowance.model_validate_json(data)
            dsn = os.environ.get("TAFFYBOP_DATABASE_URL", "")
            if not dsn:
                raise ValueError()
            database = Database.from_env()
            if args.register_allowance:
                register_extraction_allowance(database, allowance)
            summary = extraction_allowance_summary(database, allowance)
        except Exception:
            print("The finite extraction allowance could not be validated or registered.")
            return 2
        if args.register_allowance or args.check:
            print(json.dumps(summary, sort_keys=True))
            return 0
    configuration = ExtractionConfiguration.from_env()
    if not configuration.enabled:
        print("Extraction is unavailable: model, credentials and bounded live qualification are required.")
        return 2
    dsn = os.environ.get("TAFFYBOP_DATABASE_URL", "")
    root = Path(os.environ.get("TAFFYBOP_ARTIFACT_ROOT", ""))
    ledger_root = Path(os.environ.get("TAFFYBOP_DELETION_LEDGER_ROOT", ""))
    if (not dsn or not root.is_absolute() or ".." in root.parts
            or not ledger_root.is_absolute() or ".." in ledger_root.parts
            or root == ledger_root or root.is_relative_to(ledger_root) or ledger_root.is_relative_to(root)):
        print("The extraction worker requires private database, artifact and separate deletion ledger configuration.")
        return 2
    if args.check:
        print("Extraction configuration is present; no provider call was made.")
        return 0
    try:
        repository = ExtractionRepository(ProductRepository(Database.from_env(), create_artifact_store(root),
            enforce_customer_quotas=True, enforce_resource_limits=True,
            deletion_ledger=LocalDeletionLedger(ledger_root)), allowance=allowance)
    except Exception:
        print("The extraction worker could not initialize its private data stores.")
        return 2
    result = asyncio.run(ExtractionWorker(repository, JSONChatExtractionProvider(configuration)).tick())
    print("No extraction was available." if result is None else "Extraction state: " + result.status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
