"""Explicit operator reconciliation of a correlated terminal Sarvam log.

This does not retrieve a response, prove zero billing, release budget or retry.
The provider CSV lacks our request hash: attribution is an operator attestation
corroborated by a unique timestamp/key/model match and the preceding known reply.
There is no HTTP/worker entry point. Preparation is read-only; application pins
all exact evidence bytes and the complete ledger snapshot under existing locks.
"""
import csv
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import io
import json
import re
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from app.product.operational_policy import get_operational_policy
from app.product.operational_usage_reconciliation import proposal_sha256


class DisconnectReconciliationError(ValueError):
    pass


def _time(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _csv_rows(raw, year):
    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''))
    expected = ['Time (IST)', 'Request ID', 'Status', 'Error code', 'Model', 'API key',
                'Input tokens', 'Cached tokens', 'Output tokens', 'TTFT (ms)', 'Total (ms)', 'Finish reason']
    if reader.fieldnames != expected:
        raise ValueError('Unexpected provider export columns')
    rows = list(reader)
    if not 1 <= len(rows) <= 10000 or any(set(row) != set(expected) or None in row.values() for row in rows):
        raise ValueError('Invalid provider export')
    seen = set()
    for row in rows:
        request = row['Request ID']
        if not re.fullmatch(r'\d{8}_[0-9a-f-]{36}', request) or str(UUID(request[9:])) != request[9:] or request in seen:
            raise ValueError('Invalid or duplicate provider request identity')
        seen.add(request)
        timestamp = datetime.strptime(f"{year} {row['Time (IST)']}", '%Y %d %b, %H:%M:%S').replace(tzinfo=ZoneInfo('Asia/Kolkata'))
        if timestamp.astimezone(timezone.utc).strftime('%Y%m%d') != request[:8]:
            raise ValueError('Provider date does not match request identity')
        row['started_at'] = timestamp.isoformat()
    return rows


def _prepare(conn, policy_id, operation_id, csv_bytes, provider_request_id, api_key_display_name,
             operator_reference, evidence, synthetic_for_mock):
    if (not isinstance(policy_id, UUID) or not isinstance(operation_id, UUID)
            or not isinstance(csv_bytes, bytes) or not 0 < len(csv_bytes) <= 2*1024*1024
            or not isinstance(evidence, bytes) or not 0 < len(evidence) <= 2*1024*1024
            or not isinstance(operator_reference, str) or not 8 <= len(operator_reference) <= 200
            or not operator_reference.isprintable()
            or not isinstance(api_key_display_name, str) or not 1 <= len(api_key_display_name) <= 200):
        raise DisconnectReconciliationError('Exact provider CSV and operator evidence are required')
    policy = get_operational_policy(conn, policy_id, provider='sarvam', synthetic_for_mock=synthetic_for_mock, require_active=False)
    now = conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']
    if not policy.approved_at <= now < policy.valid_until:
        raise DisconnectReconciliationError('Original policy has expired')
    snapshot = conn.execute('SELECT product.operational_disconnect_snapshot(%s,%s) AS value', (policy_id, operation_id)).fetchone()['value']
    try:
        run, dispatch, budget = snapshot['run'], snapshot['dispatch'], snapshot['provider_reservation']
        payload = run['payload']
        reservation = next(r for r in snapshot['reservations'] if r['operation_id'] == str(operation_id))
        outcome = next(o for o in snapshot['outcomes'] if o['operation_id'] == str(operation_id))
        provider_outcome = snapshot['provider_outcome']
        known = {q['operation_id'] for q in snapshot['legacy_reconciliations'] + snapshot['disconnect_reconciliations']}
        covered = {q['legacy_event_id'] for q in snapshot['legacy_reconciliations']}
        covered.update(i for q in snapshot['disconnect_reconciliations'] for i in q['event_ids'])
        events = [e for e in snapshot['events'] if e['id'] not in covered]
        issued = _time(dispatch['issued_at'])
        rows = _csv_rows(csv_bytes, issued.astimezone(ZoneInfo('Asia/Kolkata')).year)
        candidates = [r for r in rows if r['API key'] == api_key_display_name and abs((_time(r['started_at'])-issued).total_seconds()) <= 1]
        if len(candidates) != 1:
            raise ValueError('Provider timestamp is ambiguous')
        record = candidates[0]
        if (record['Request ID'] != provider_request_id or record['Status'] != '499'
                or record['Error code'] != 'client_disconnected' or record['Model'] != 'gemma4'
                or [record[n] for n in ('Input tokens', 'Cached tokens', 'Output tokens')] != ['0', '0', '0']
                or record['Finish reason'] != '' or record['TTFT (ms)'] != ''
                or not 59000 <= int(record['Total (ms)']) <= 61000
                or payload['status'] != 'submission_unknown' or payload['issues'] != ['extraction_submission_unknown']
                or payload['settings']['provider'] != 'sarvam' or payload['settings']['model'] != record['Model']
                or run['raw_artifact_id'] is not None or snapshot['artifact'] is not None or payload.get('values') is not None
                or payload.get('provider_model') is not None
                or any(payload['usage'].get(name) is not None for name in ('input_tokens', 'output_tokens', 'estimated_cost_inr', 'estimate_price_version'))
                or outcome['status'] != 'unknown' or outcome['actual_amount'] is not None
                or outcome['reason'] != 'extraction_submission_unknown' or outcome['halt_reason'] != 'provider_dispatch_unknown'
                or provider_outcome['result_status'] != 'submission_unknown' or provider_outcome['actual_estimated_cost_inr'] is not None
                or provider_outcome['halt_reason'] != 'extraction_submission_unknown'
                or provider_outcome['input_tokens'] is not None or provider_outcome['output_tokens'] is not None
                or reservation['policy_id'] != str(policy_id) or reservation['owner_key'] != run['owner_key']
                or reservation['request_sha256'] != dispatch['request_sha256'] or budget['request_sha256'] != dispatch['request_sha256']
                or Decimal(str(budget['reserved_estimated_cost_inr'])) != Decimal(str(reservation['reserved_amount']))
                or budget['authorization_id'] != dispatch['authorization_id'] or run['claim_token'] != dispatch['claim_token']
                or snapshot['budget']['account_evidence']['operational_policy_id'] != str(policy_id)
                or snapshot['budget']['account_evidence']['credential_sha256'] != policy.credential_sha256
                or snapshot['other_unresolved_runs'] or len(events) != 2):
            raise ValueError('Local and provider records do not match')
        elapsed = (_time(payload['updated_at']) - issued).total_seconds()
        duration = int(record['Total (ms)']) / 1000
        if not duration-5 <= elapsed <= duration+15:
            raise ValueError('Local failure timing does not match provider request')
        for event in events:
            delay = (_time(event['created_at']) - issued).total_seconds()
            if event['legacy'] or event['reason'] != 'provider_dispatch_unknown' or not 0 <= delay <= elapsed+15:
                raise ValueError('Unexplained halt event')
        outcomes = {o['operation_id']: o for o in snapshot['outcomes']}
        for other in snapshot['reservations']:
            if other['operation_id'] == str(operation_id) or other['operation_id'] in known:
                continue
            settled = outcomes.get(other['operation_id'])
            if (settled is None or settled['halt_reason'] is not None or settled['actual_amount'] is None
                    or Decimal(str(settled['actual_amount'])) > Decimal(str(other['reserved_amount']))):
                raise ValueError('Another request is unresolved')
        prior_matches = []
        for prior in snapshot['prior_correlations']:
            prior_time = _time(prior['issued_at'])
            matching = [r for r in rows if r['API key'] == api_key_display_name and r['Model'] == prior['model']
                and abs((_time(r['started_at'])-prior_time).total_seconds()) <= 1]
            if (len(matching) == 1 and matching[0]['Status'] == '200' and matching[0]['Error code'] == ''
                    and matching[0]['Finish reason'] == 'length'
                    and matching[0]['Input tokens'] == str(prior['input_tokens'])
                    and matching[0]['Output tokens'] == str(prior['output_tokens'])
                    and prior_time < issued):
                prior_matches.append({'operation_id': prior['operation_id'], 'provider_request_id': matching[0]['Request ID']})
        if not prior_matches:
            raise ValueError('Dedicated key mapping lacks prior known-response corroboration')
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration, IndexError, UnicodeError):
        raise DisconnectReconciliationError('Provider log does not uniquely corroborate this exact disconnected request') from None
    return {'version': 'sarvam-disconnect-log/1', 'operation_id': str(operation_id), 'policy_id': str(policy_id),
        'event_ids': [e['id'] for e in events], 'provider_request_id': provider_request_id,
        'provider_started_at': record['started_at'], 'api_key_display_name': api_key_display_name,
        'reported_status': 499, 'reported_error': 'client_disconnected', 'reported_input_tokens': 0,
        'reported_output_tokens': 0, 'reported_duration_ms': int(record['Total (ms)']),
        'correlation_kind': 'operator_time_key_model_with_prior_response_no_body_hash',
        'prior_correlations': prior_matches, 'request_sha256': reservation['request_sha256'],
        'source_sha256': reservation['source_sha256'], 'credential_sha256': policy.credential_sha256,
        'account_reference': policy.account_reference, 'reserved_amount_unchanged': str(reservation['reserved_amount']),
        'actual_invoice_amount_known': False, 'original_status_unchanged': 'submission_unknown',
        'csv_sha256': sha256(csv_bytes).hexdigest(), 'evidence_sha256': sha256(evidence).hexdigest(),
        'operator_reference': operator_reference, 'snapshot_sha256': proposal_sha256(snapshot)}, snapshot


def prepare(database, policy_id, operation_id, *, csv_bytes, provider_request_id, api_key_display_name,
            operator_reference, evidence, synthetic_for_mock=False):
    with database.connect() as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        return _prepare(conn, policy_id, operation_id, csv_bytes, provider_request_id, api_key_display_name,
                        operator_reference, evidence, synthetic_for_mock)[0]


def apply(database, proposal, *, expected_proposal_sha256, csv_bytes, evidence, synthetic_for_mock=False):
    if (proposal_sha256(proposal) != expected_proposal_sha256
            or sha256(csv_bytes).hexdigest() != proposal['csv_sha256']
            or sha256(evidence).hexdigest() != proposal['evidence_sha256']):
        raise DisconnectReconciliationError('Exact reviewed proposal and evidence bytes are required')
    policy_id, operation_id = UUID(proposal['policy_id']), UUID(proposal['operation_id'])
    with database.connect() as conn:
        for key in (103, 107, 120):
            conn.execute('SELECT pg_advisory_xact_lock(729041,%s)', (key,))
        existing = conn.execute('SELECT proposal_sha256 FROM product.operational_disconnect_reconciliations WHERE operation_id=%s', (operation_id,)).fetchone()
        if existing:
            if existing['proposal_sha256'] != expected_proposal_sha256:
                raise DisconnectReconciliationError('A different reconciliation already exists')
            return {'applied': False, 'operation_id': str(operation_id), 'historical_rows_changed': False}
        current, snapshot = _prepare(conn, policy_id, operation_id, csv_bytes, proposal['provider_request_id'],
            proposal['api_key_display_name'], proposal['operator_reference'], evidence, synthetic_for_mock)
        if current != proposal:
            raise DisconnectReconciliationError('Provider ledger changed after preparation; prepare and review again')
        names = ('event_ids', 'provider_request_id', 'provider_started_at', 'api_key_display_name', 'reported_status',
                 'reported_error', 'reported_input_tokens', 'reported_output_tokens', 'reported_duration_ms',
                 'correlation_kind', 'csv_sha256', 'evidence_sha256', 'operator_reference')
        conn.execute('INSERT INTO product.operational_disconnect_reconciliations '
            '(operation_id,policy_id,' + ','.join(names) + ',proposal_sha256,snapshot) VALUES ('
            + ','.join(['%s']*(len(names)+4)) + ')',
            (operation_id, policy_id, *(proposal[n] for n in names), expected_proposal_sha256, Jsonb(snapshot)))
    return {'applied': True, 'operation_id': str(operation_id), 'historical_rows_changed': False}


def resolved_payload(conn, payload, operation_id):
    """Read-only presentation overlay; original unknown facts and usage survive."""
    if payload.get('status') == 'submission_unknown' and operation_id is not None and conn.execute(
            'SELECT product.extraction_disconnect_resolved(%s) AS resolved', (operation_id,)).fetchone()['resolved']:
        return {**payload, 'status': 'failed', 'issues': [*payload.get('issues', []), 'provider_disconnect_confirmed']}
    return payload
