"""Queue cancellation uses temporary stores and an in-memory transport only."""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from ceb_emailer import delivery
from ceb_emailer.mail import Submission
from ceb_emailer.service import Service
from ceb_emailer.storage import Store


class Transport:
    def __init__(self):
        self.calls = []
        self.filing_calls = []
        self.on_submit = None
        self.last_sent_detail = 'Fictional Sent copy filed'

    def submit(self, raw, envelope_from, recipients):
        self.calls.append((raw, envelope_from, recipients))
        if self.on_submit:
            self.on_submit()
        return Submission('accepted', recipients, {}, 'Fictional accepted result')

    def file_sent(self, raw, message_id, *, reconcile_only=False):
        self.filing_calls.append((raw, message_id, reconcile_only))
        return 'filed'


@pytest.fixture
def service(tmp_path):
    svc = Service(Store(tmp_path / 'cancellation data'))
    svc.seed_demo()
    svc.save_settings({'rate_seconds': 0})
    return svc


def prepare(service, ids=('DEMO-001',), *, approve=True):
    batch = service.prepare_batch(list(ids), 'Fictional subject', 'Hello {customer_name}')
    return service.approve_batch(batch['id'], batch['review_digest']) if approve else batch


def snapshots(service, batch_id):
    """Saved approval, manifests and RFC/attachment bytes must not be rewritten."""
    with service.store.connect() as db:
        return (
            dict(db.execute('SELECT data,due_at,created_at FROM batches WHERE id=?', (batch_id,)).fetchone()),
            [dict(row) for row in db.execute('SELECT id,data,raw,due_at FROM messages WHERE batch_id=? ORDER BY rowid', (batch_id,))],
            [dict(row) for row in db.execute('SELECT * FROM approvals WHERE batch_id=? ORDER BY id', (batch_id,))],
        )


def test_cancel_pending_while_submission_is_blocked_preserves_result_and_filing(service):
    batch = prepare(service, ('DEMO-001', 'DEMO-002', 'DEMO-003'))
    before = snapshots(service, batch['id'])
    transport = Transport()
    submitted, release = threading.Event(), threading.Event()
    result, errors = [], []

    def block_submission():
        submitted.set()
        assert release.wait(10), 'The cancellation test did not release its transport.'

    def run():
        try:
            result.append(delivery.run_once(service.store, lambda cfg: transport))
        except BaseException as exc:
            errors.append(exc)

    transport.on_submit = block_submission
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert submitted.wait(10)
        assert service.get_batch(batch['id'])['messages'][0]['state'] == 'sending'
        # A separate Service/SQLite connection cancels without waiting for SMTP.
        cancelled = Service(Store(service.store.root)).cancel_batch(batch['id'])
        assert [m['state'] for m in cancelled['messages']] == ['sending', 'cancelled', 'cancelled']
        assert cancelled['status'] == 'cancelled'
    finally:
        release.set()
        worker.join(timeout=10)
    assert not worker.is_alive()
    assert not errors
    completed = service.get_batch(batch['id'])
    assert [m['state'] for m in completed['messages']] == ['accepted', 'cancelled', 'cancelled']
    assert completed['messages'][0]['sent_state'] == 'filed'
    assert completed['messages'][0]['result']['submission_state'] == 'accepted'
    assert completed['status'] == 'cancelled'
    assert result[0]['submitted'] == result[0]['accepted'] == result[0]['filed'] == 1
    assert len(transport.calls) == len(transport.filing_calls) == 1
    assert snapshots(service, batch['id']) == before
    delivery.run_once(Store(service.store.root), lambda cfg: transport)
    assert len(transport.calls) == len(transport.filing_calls) == 1


def test_cancel_during_pacing_stops_the_next_message(service, monkeypatch):
    service.save_settings({'rate_seconds': 5})
    batch = prepare(service, ('DEMO-001', 'DEMO-002'))
    transport = Transport()
    waits = []

    def cancel_during_wait(delay):
        waits.append(delay)
        service.cancel_batch(batch['id'])

    monkeypatch.setattr(delivery.time, 'sleep', cancel_during_wait)
    result = delivery.run_once(service.store, lambda cfg: transport)
    assert waits and len(transport.calls) == result['submitted'] == 1
    assert [m['state'] for m in service.get_batch(batch['id'])['messages']] == ['accepted', 'cancelled']


def test_cancellation_between_validation_and_submission_claim_prevents_send(service, monkeypatch):
    batch = prepare(service)
    validate = delivery._validate

    def cancel_after_validation(row):
        details = validate(row)
        service.cancel_batch(batch['id'])
        return details

    monkeypatch.setattr(delivery, '_validate', cancel_after_validation)
    transport = Transport()
    result = delivery.run_once(service.store, lambda cfg: transport)
    assert result['submitted'] == 0
    assert not transport.calls
    assert service.get_batch(batch['id'])['messages'][0]['state'] == 'cancelled'


def test_validation_failure_cannot_overwrite_concurrent_cancellation(service, monkeypatch):
    batch = prepare(service)

    def cancel_then_fail(row):
        service.cancel_batch(batch['id'])
        raise ValueError('Fictional validation failure after cancellation')

    monkeypatch.setattr(delivery, '_validate', cancel_then_fail)
    transport = Transport()
    result = delivery.run_once(service.store, lambda cfg: transport)
    saved = service.get_batch(batch['id'])
    assert not transport.calls
    assert result['failed'] == result['submitted'] == 0
    assert saved['status'] == saved['messages'][0]['state'] == 'cancelled'
    assert saved['messages'][0]['result'] == {}


def test_overdue_check_cannot_overwrite_concurrent_cancellation(service, monkeypatch):
    batch = prepare(service)
    validate = delivery._validate

    def cancel_after_validation(row):
        details = validate(row)
        service.cancel_batch(batch['id'])
        return details

    monkeypatch.setattr(delivery, '_validate', cancel_after_validation)
    transport = Transport()
    result = delivery.run_once(service.store, lambda cfg: transport, now=datetime.now(timezone.utc) + timedelta(days=1))
    saved = service.get_batch(batch['id'])
    assert not transport.calls
    assert result['overdue'] == result['submitted'] == 0
    assert saved['status'] == saved['messages'][0]['state'] == 'cancelled'


def test_cancellation_racing_status_refresh_keeps_batch_cancelled(service, monkeypatch):
    batch = prepare(service)
    connect = service.store.connect
    refresh_has_read_batch, cancellation_started, cancellation_done = (threading.Event() for _ in range(3))
    errors = []

    def cancel():
        assert refresh_has_read_batch.wait(10)
        cancellation_started.set()
        try:
            # Use an uninstrumented separate store/connection.
            Service(Store(service.store.root)).cancel_batch(batch['id'])
        except BaseException as exc:
            errors.append(exc)
        finally:
            cancellation_done.set()

    def traced_connect():
        db = connect()

        def trace(statement):
            if statement.startswith('SELECT state,sent_state,due_at FROM messages'):
                refresh_has_read_batch.set()
                assert cancellation_started.wait(10)
                # With no write transaction the competing cancellation can
                # commit here; its newer status must never be overwritten.
                if not db.in_transaction:
                    assert cancellation_done.wait(10)

        db.set_trace_callback(trace)
        return db

    monkeypatch.setattr(service.store, 'connect', traced_connect)
    cancellation = threading.Thread(target=cancel)
    cancellation.start()
    delivery._refresh_batches(service.store, lambda: datetime.now(timezone.utc))
    cancellation.join(timeout=10)
    assert not cancellation.is_alive()
    assert not errors
    assert service.get_batch(batch['id'])['status'] == 'cancelled'


def test_cancellation_affects_only_the_chosen_batch(service):
    cancelled = prepare(service, ('DEMO-001', 'DEMO-002'))
    remaining = prepare(service, ('DEMO-003',))
    remaining_before = service.get_batch(remaining['id'])
    service.cancel_batch(cancelled['id'])
    assert service.get_batch(remaining['id']) == remaining_before
    transport = Transport()
    result = delivery.run_once(service.store, lambda cfg: transport)
    assert result['submitted'] == len(transport.calls) == 1
    assert transport.calls[0][2] == remaining['messages'][0]['to'] + remaining['messages'][0]['cc'] + remaining['messages'][0]['bcc']
    assert all(m['state'] == 'cancelled' for m in service.get_batch(cancelled['id'])['messages'])
    assert service.get_batch(remaining['id'])['status'] == 'finished'


@pytest.mark.parametrize(('state', 'sent_state', 'status'), [
    ('accepted', 'filed', 'finished'), ('partial', 'filed', 'attention'),
    ('failed', 'none', 'attention'), ('uncertain', 'none', 'attention'),
    ('sending', 'none', 'queued'),
])
def test_cancelling_without_pending_messages_is_a_no_op(service, state, sent_state, status):
    batch = prepare(service)
    result = {'detail': 'Retained original result', 'accepted': ['fictional@example.com']}
    with service.store.connect() as db:
        db.execute('UPDATE messages SET state=?,sent_state=?,result=? WHERE batch_id=?', (state, sent_state, json.dumps(result), batch['id']))
        db.execute('UPDATE batches SET status=? WHERE id=?', (status, batch['id']))
    before = service.get_batch(batch['id'])
    frozen = snapshots(service, batch['id'])
    assert service.cancel_batch(batch['id']) == before
    assert service.cancel_batch(batch['id']) == before
    assert snapshots(service, batch['id']) == frozen


@pytest.mark.parametrize('state', ['review', 'scheduled', 'overdue'])
def test_cancel_saved_review_schedule_and_overdue_hold(service, state):
    batch = prepare(service, approve=False)
    if state == 'scheduled':
        service.approve_batch(batch['id'], batch['review_digest'], datetime.now(timezone.utc) + timedelta(days=1))
    elif state == 'overdue':
        service.approve_batch(batch['id'], batch['review_digest'])
        delivery.run_once(service.store, lambda cfg: Transport(), now=datetime.now(timezone.utc) + timedelta(days=1))
    before = snapshots(service, batch['id'])
    saved = service.cancel_batch(batch['id'])
    assert saved['status'] == saved['messages'][0]['state'] == 'cancelled'
    assert snapshots(service, batch['id']) == before
    transport = Transport()
    assert delivery.run_once(service.store, lambda cfg: transport)['submitted'] == 0
    assert not transport.calls


def test_cancel_missing_batch_reports_error_and_preserves_existing_queue(service):
    batch = prepare(service)
    before = service.get_batch(batch['id'])
    with pytest.raises(ValueError, match='could not be found'):
        service.cancel_batch('CEB-MISSING')
    assert service.get_batch(batch['id']) == before
