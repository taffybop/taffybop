"""Operator-only, content-free snapshots of durable work and cleanup backlog.

This reports recorded database state, not provider health or the final bill.
It never reclaims leases, retries work, releases reservations, or scans private
files. Use readiness checks for the separately bound deletion ledger/storage.
"""

from app.product.database import Database


def operational_summary(database: Database) -> dict:
    """Read one consistent, bounded-time aggregate snapshot without mutations."""
    with database.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout='5s'")
        now=conn.execute("SELECT transaction_timestamp() AS now").fetchone()["now"]
        stages={}
        for name,table,states in (
            ("parse","jobs",("queued","submitting","running","submission_unknown","cancel_requested","succeeded","failed","cancelled")),
            ("extraction","extractions",("queued","extracting","submission_unknown","succeeded","needs_review","failed")),
        ):
            # Table names are fixed above, never accepted from an operator or request.
            counts={state:0 for state in states}
            for row in conn.execute(f"SELECT payload->>'status' AS state,count(*) AS n FROM product.{table} GROUP BY 1"):
                counts[row["state"]]=row["n"]
            queue=conn.execute(f"""SELECT
                max(greatest(0,extract(epoch FROM (%s::timestamptz-(j.payload->>'created_at')::timestamptz)))) AS oldest,
                count(*) FILTER (WHERE d.state<>'active' OR d.expires_at<=%s) AS unavailable
                FROM product.{table} j JOIN product.documents d ON d.id=j.document_id
                WHERE j.payload->>'status'='queued'""",(now,now)).fetchone()
            stages[name]={"states":counts,"oldest_queued_seconds":float(queue["oldest"]) if queue["oldest"] is not None else None,
                          "queued_unavailable_sources":queue["unavailable"]}
        parse=conn.execute("""SELECT count(*) AS held_slots,
            count(*) FILTER (WHERE lease_until<=%s) AS expired_leases,
            coalesce(sum(poll_failures),0) AS recorded_poll_failures
            FROM product.worker_executions WHERE capacity_slot IS NOT NULL""",(now,)).fetchone()
        stages["parse"].update({key:int(value) for key,value in parse.items()})
        control=conn.execute("SELECT admission_paused FROM product.worker_control WHERE singleton").fetchone()
        stages["parse"]["admission_paused"]=control["admission_paused"]
        extraction=conn.execute("""SELECT count(*) AS held_slots,
            count(*) FILTER (WHERE payload->>'status'='extracting' AND lease_until<=%s) AS expired_leases
            FROM product.extractions WHERE payload->>'status' IN ('extracting','submission_unknown')""",(now,)).fetchone()
        stages["extraction"].update(extraction)
        retention=conn.execute("""WITH unavailable AS (
                SELECT d.id,EXISTS(SELECT 1 FROM product.document_content_purges p WHERE p.document_id=d.id) AS purged,
                    EXISTS(SELECT 1 FROM product.jobs j WHERE j.document_id=d.id
                        AND j.payload->>'status' NOT IN ('queued','succeeded','failed','cancelled'))
                    OR EXISTS(SELECT 1 FROM product.extractions e WHERE e.document_id=d.id
                        AND e.payload->>'status' IN ('extracting','submission_unknown')) AS blocked
                FROM product.documents d WHERE d.state<>'active' OR d.expires_at<=%s
            ) SELECT count(*) AS unavailable_documents,
                count(*) FILTER(WHERE NOT purged) AS awaiting_cleanup_documents,
                count(*) FILTER(WHERE NOT purged AND NOT blocked) AS cleanup_ready_documents,
                count(*) FILTER(WHERE NOT purged AND blocked) AS cleanup_blocked_documents,
                (SELECT count(*) FROM product.artifacts a JOIN unavailable d ON d.id=a.document_id
                    WHERE NOT EXISTS(SELECT 1 FROM product.artifact_purges p WHERE p.artifact_id=a.id)) AS pending_artifacts,
                (SELECT coalesce(sum(a.size_bytes),0) FROM product.artifacts a JOIN unavailable d ON d.id=a.document_id
                    WHERE NOT EXISTS(SELECT 1 FROM product.artifact_purges p WHERE p.artifact_id=a.id)) AS pending_artifact_bytes
            FROM unavailable""",(now,)).fetchone()
    return {"schema_version":1,"observed_at":now.isoformat(),**stages,
            "retention":{key:int(value) for key,value in retention.items()}}
