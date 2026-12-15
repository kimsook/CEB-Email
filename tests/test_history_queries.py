"""History browsing reads bounded metadata pages, never stored email/PDF bytes."""
import csv
import json
import sqlite3
from datetime import date, datetime, timedelta

import pytest

from ceb_emailer.service import Service
from ceb_emailer.storage import Store


@pytest.fixture
def service(tmp_path):
    return Service(Store(tmp_path / 'history'))


def seed(service, timestamps, *, names=None, mode='live_test'):
    """Insert fictional metadata directly; these are never approved or sent."""
    records = []
    for index, timestamp in enumerate(timestamps):
        batch_id = f'BATCH-{index // 10:05d}'
        message = dict(
            id=f'MESSAGE-{index:06d}', batch_id=batch_id, customer_id=f'ACCOUNT-{index:06d}',
            customer_name=names[index] if names else f'Fictional Venue {index}',
            from_address='sender@example.com', to=[f'fictional{index}@example.com'], cc=[], bcc=[],
            reply_to='', subject='Fictional invoice', body='Hello, this is a fictional local test.',
            invoice_numbers=[str(index)], message_id=f'<fictional-{index}@example.com>',
            attachments=[{'name': f'fictional-{index}.pdf', 'size': 1, 'sha256': 'fictional'}],
            raw_sha256='fictional', errors=[], warnings=[],
        )
        records.append((message, timestamp))
    with service.store.connect() as db:
        for batch_id in dict.fromkeys(message['batch_id'] for message, _ in records):
            messages = [message for message, _ in records if message['batch_id'] == batch_id]
            created = '2026-01-01T10:00:00+00:00'
            manifest = dict(id=batch_id, kind='invoice', created_at=created,
                            config={'mode': mode}, messages=messages)
            db.execute('INSERT INTO batches VALUES(?,?,?,?,?)',
                       (batch_id, json.dumps(manifest), 'review', None, created))
        db.executemany('''INSERT INTO messages
            (id,batch_id,customer_id,data,raw,state,sent_state,due_at,updated_at,result)
            VALUES(?,?,?,?,?,?,?,?,?,?)''',
            [(message['id'], message['batch_id'], message['customer_id'], json.dumps(message),
              b'FICTIONAL RFC/PDF BYTES MUST NOT BE READ', 'review', 'none', None,
              timestamp, json.dumps({'detail': 'Fictional result'}))
             for message, timestamp in records])
    return [message for message, _ in records]


def forbid_full_reads(service, monkeypatch):
    original_connect = service.store.connect
    statements = []

    def connect():
        db = original_connect()

        def authorizer(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == 'messages' and column == 'raw':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorizer)
        db.set_trace_callback(statements.append)
        return db

    def forbidden(*args, **kwargs):
        pytest.fail('History metadata queries must not load complete batches')

    monkeypatch.setattr(service.store, 'connect', connect)
    monkeypatch.setattr(service, 'get_batch', forbidden)
    monkeypatch.setattr(service, 'list_batches', forbidden)
    return statements


def test_pages_are_bounded_stable_and_read_only_metadata(service, monkeypatch):
    stamp = '2026-12-14T12:00:00+00:00'
    originals = seed(service, [stamp] * 137)
    statements = forbid_full_reads(service, monkeypatch)
    converted = []
    original_item = service._history_item

    def item(row):
        converted.append(row['data'])
        return original_item(row)

    monkeypatch.setattr(service, '_history_item', item)
    first = service.history_page()
    assert len(converted) == 50
    assert first['total'] == 137 and first['has_next']
    assert first['limit'] == 50 and first['offset'] == 0
    pages = [first, service.history_page(offset=50), service.history_page(offset=100)]
    assert [len(page['items']) for page in pages] == [50, 50, 37]
    assert not pages[-1]['has_next']
    ids = [message['id'] for page in pages for message in page['items']]
    assert ids == sorted((message['id'] for message in originals), reverse=True)
    assert len(set(ids)) == 137
    assert service.history_page(offset=999)['items'] == []
    assert any('LIMIT 50 OFFSET 50' in statement for statement in statements)
    assert len(service.history()) == 137


def test_update_time_not_creation_time_controls_dates_and_order(service):
    seed(service, ['2026-12-13T23:59:59.999999+00:00', '2026-12-14T00:00:00+00:00',
                   '2026-12-14T00:00:00.000001+00:00', '2026-12-15T00:00:00+00:00'])
    page = service.history_page(start_date='2026-12-14', end_date=date(2026, 12, 14))
    assert [message['id'] for message in page['items']] == ['MESSAGE-000002', 'MESSAGE-000001']
    assert page['total'] == 2
    assert all(message['created_at'].startswith('2026-01-01') for message in page['items'])


def test_count_and_page_share_one_read_snapshot_while_worker_changes_row(service, monkeypatch):
    seed(service, ['2026-12-14T12:00:00+00:00'])
    original_select = service._history_select

    def select_after_worker_update():
        # A separate WAL writer changes the row between COUNT and page SELECT.
        with service.store.connect() as db:
            db.execute("UPDATE messages SET updated_at='2026-11-14T12:00:00+00:00',state='accepted'")
        return original_select()

    monkeypatch.setattr(service, '_history_select', select_after_worker_update)
    page = service.history_page(start_date='2026-12-01', end_date='2026-12-31')
    assert page['total'] == len(page['items']) == 1
    assert page['items'][0]['state'] == 'review'
    assert page['items'][0]['updated_at'] == '2026-12-14T12:00:00+00:00'


@pytest.mark.parametrize(('day', 'start', 'end', 'hours'), [
    ('2026-12-14', '2026-12-14T00:00:00+00:00', '2026-12-15T00:00:00+00:00', 24),
    ('2026-07-01', '2026-06-30T23:00:00+00:00', '2026-07-01T23:00:00+00:00', 24),
    ('2026-03-29', '2026-03-29T00:00:00+00:00', '2026-03-29T23:00:00+00:00', 23),
    ('2026-10-25', '2026-10-24T23:00:00+00:00', '2026-10-26T00:00:00+00:00', 25),
])
def test_inclusive_dublin_day_uses_correct_utc_boundaries(service, day, start, end, hours):
    assert service._history_dates(day, day) == (start, end)
    assert (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() == hours * 3600
    before = (datetime.fromisoformat(start) - timedelta(microseconds=1)).isoformat()
    last = (datetime.fromisoformat(end) - timedelta(microseconds=1)).isoformat()
    seed(service, [before, start, last, end])
    assert [message['id'] for message in service.history_page(start_date=day, end_date=day)['items']] == [
        'MESSAGE-000002', 'MESSAGE-000001']


def test_search_preserves_literal_unicode_and_complete_snapshot_fields(service):
    seed(service, ['2026-12-14T12:00:00+00:00'] * 4,
         names=['Straße Café', '100%_Fictional', '100XXFictional', 'Different venue'])
    assert [message['customer_name'] for message in service.history_page('STRASSE')['items']] == ['Straße Café']
    assert [message['customer_name'] for message in service.history_page('%_')['items']] == ['100%_Fictional']
    assert service.history_page("' OR 1=1 --")['items'] == []
    for term in ('fictional0@example.com', '<fictional-0@example.com>', 'fictional-0.pdf',
                 'ACCOUNT-000000', 'Fictional result', 'Hello, this is', 'live_test'):
        paged = service.history_page(term)['items']
        old_style = [message for message in service.history()
                     if term.casefold() in json.dumps(message, ensure_ascii=False).casefold()]
        assert paged == old_style


def test_export_streams_all_filtered_pages_and_preserves_csv_safety(service, tmp_path, monkeypatch):
    seed(service, ['2026-12-14T12:00:00+00:00'] * 120 + ['2026-11-14T12:00:00+00:00'],
         names=['=Fictional formula'] * 121)
    forbid_full_reads(service, monkeypatch)
    service.history = lambda *args: pytest.fail('Export must stream, not load history()')
    path = tmp_path / 'filtered.csv'
    service.export_history(path, 'Fictional', start_date='2026-12-01', end_date='2026-12-31')
    with path.open(encoding='utf-8-sig', newline='') as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 120
    assert all(row['customer_name'] == "'=Fictional formula" for row in rows)
    assert all(row['updated_at'].startswith('2026-12-14') for row in rows)
    assert all(row['attachments'].startswith('fictional-') for row in rows)
    service.export_history(path)
    with path.open(encoding='utf-8-sig', newline='') as file:
        assert len(list(csv.DictReader(file))) == 121


def test_summaries_count_all_states_without_loading_batches(service, monkeypatch):
    records = seed(service, ['2026-12-14T12:00:00+00:00'] * 13, mode='live_test')
    with service.store.connect() as db:
        for message, state in zip(records, ['review', 'queued', 'overdue', 'accepted', 'sending',
                                            'failed', 'partial', 'uncertain', 'cancelled', 'accepted']):
            db.execute('UPDATE messages SET state=? WHERE id=?', (state, message['id']))
    service.store.save_settings({'mode': 'mock'})
    forbid_full_reads(service, monkeypatch)
    summaries = service.batch_summaries()
    assert [summary['id'] for summary in summaries] == ['BATCH-00001', 'BATCH-00000']
    assert [summary['message_count'] for summary in summaries] == [3, 10]
    assert [summary['pending_count'] for summary in summaries] == [3, 3]
    assert all(summary['kind'] == 'invoice' and summary['mode'] == 'live_test' for summary in summaries)
    assert all(message['mode'] == 'live_test' for message in service.history_page()['items'])
    assert all('messages' not in summary and 'config' not in summary for summary in summaries)


def test_query_matches_real_snapshot_and_still_preserves_original_fields(service, monkeypatch):
    service.seed_demo()
    batch = service.prepare_batch(['DEMO-001'], 'Real API fictional review', 'Hello {greeting_name}')
    snapshot = batch['messages'][0]
    expected = dict(snapshot, batch_id=batch['id'], mode=batch['config']['mode'], created_at=batch['created_at'])
    forbid_full_reads(service, monkeypatch)
    assert service.history() == [expected]
    assert service.history_page()['items'] == [expected]


@pytest.mark.parametrize('kwargs', [
    {'limit': 0}, {'limit': 1001}, {'limit': True}, {'offset': -1}, {'offset': 1.5},
    {'start_date': 'invalid'}, {'end_date': '2026-02-30'},
    {'start_date': '2026-12-14', 'end_date': '2026-12-13'},
    {'start_date': datetime(2026, 12, 14)}, {'end_date': '9999-12-31'},
])
def test_invalid_filters_are_rejected(service, kwargs):
    with pytest.raises(ValueError):
        service.history_page(**kwargs)


def test_history_index_is_added_idempotently_to_existing_database(service):
    with service.store.connect() as db:
        db.execute('DROP INDEX messages_history_time')
    reopened = Store(service.store.root)
    Store(service.store.root)
    with reopened.connect() as db:
        indexes = [row['name'] for row in db.execute('PRAGMA index_list(messages)')]
        assert indexes.count('messages_history_time') == 1
        plan = list(db.execute('''EXPLAIN QUERY PLAN SELECT id FROM messages
            WHERE updated_at>=? AND updated_at<? ORDER BY updated_at DESC,id DESC LIMIT 50''',
            ('2026-12-01T00:00:00+00:00', '2027-01-01T00:00:00+00:00')))
    assert any('messages_history_time' in row['detail'] for row in plan)
