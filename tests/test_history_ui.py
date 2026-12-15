"""History stays bounded, filterable and safe as a mailbox's records accumulate."""
import csv
import json
import os
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from ceb_emailer import delivery, mail, ui
from ceb_emailer.service import Service
from ceb_emailer.storage import Store
from ceb_emailer.ui import MainWindow


NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
        return cls.fromisoformat(value.isoformat())


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 14)


@pytest.fixture(scope='module')
def qt():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def isolated_history_display(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('A history display test attempted delivery, mailbox access or credentials')

    for module, name in ((mail, '_open_smtp'), (mail, '_open_imap'), (mail, '_secure_backend'),
                         (mail.smtplib, 'SMTP'), (mail.smtplib, 'SMTP_SSL'),
                         (mail.imaplib, 'IMAP4_SSL'), (ui, 'run_once'), (delivery, 'run_once'),
                         (ui, 'test_connections'), (ui, 'save_password'), (ui, 'repair_sent_copies')):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr(ui, 'datetime', FixedDatetime)
    monkeypatch.setattr(ui, 'date', FixedDate)
    monkeypatch.setattr(ui.QMessageBox, 'information', lambda *args: None)
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: pytest.fail(str(args[-1])))


@pytest.fixture
def records(tmp_path):
    """Use a genuine message's shape, then insert a sizeable metadata-only fixture."""
    store = Store(tmp_path / 'history-data')
    svc = Service(store)
    svc.save_customer(dict(id='FICTIONAL', name='Fictional Venue', to=['venue@example.com']))
    prepared = svc.prepare_batch(['FICTIONAL'], 'Fictional invoice', 'Fictional test only.')
    with store.connect() as db:
        source = db.execute('SELECT * FROM messages').fetchone()
        source_data, raw = json.loads(source['data']), source['raw']
        db.execute('DELETE FROM messages')
        db.execute('DELETE FROM batches')
        for batch_id in ('CEB-HISTORY-TARGET', 'CEB-HISTORY-OTHER'):
            manifest = deepcopy(prepared)
            manifest.update(id=batch_id, messages=[])
            manifest['config']['mode'] = 'live'
            db.execute('INSERT INTO batches VALUES(?,?,?,?,?)', (
                batch_id, json.dumps(manifest), 'queued', NOW.isoformat(), NOW.isoformat(),
            ))

        inserted = []

        def insert(number, when, *, batch='CEB-HISTORY-TARGET', label='Current Venue', state='queued'):
            data = deepcopy(source_data)
            message_id = f'history-{number:04d}'
            data.update(id=message_id, batch_id=batch, customer_id=f'F-{number:04d}',
                        customer_name=f'{label} {number:03d}', to=[f'venue{number}@example.com'],
                        cc=[], bcc=[], subject='Invoice run current' if number % 2 == 0 else 'Accounts update current',
                        message_id=f'<history-{number}@example.com>')
            db.execute('INSERT INTO messages(id,batch_id,customer_id,data,raw,state,sent_state,due_at,updated_at) '
                       'VALUES(?,?,?,?,?,?,?,?,?)', (
                           message_id, batch, data['customer_id'], json.dumps(data), raw, state,
                           'pending' if state == 'accepted' else 'none', when.isoformat(), when.isoformat(),
                       ))
            inserted.append(dict(id=message_id, batch_id=batch, state=state, updated_at=when.isoformat()))

        for number in range(125):
            insert(number, NOW - timedelta(minutes=number), state='accepted' if number == 0 else 'queued')
        # This member of the target batch sits outside the default month and all visible pages.
        insert(125, datetime(2026, 11, 3, 10, tzinfo=timezone.utc), label='Previous Month Venue')
        for number in range(126, 146):
            insert(number, datetime(2026, 11, 12, 9, tzinfo=timezone.utc) + timedelta(minutes=number),
                   batch='CEB-HISTORY-OTHER', label='Previous Month Venue')
        for number in range(146, 150):
            insert(number, datetime(2026, 1, 5, 9, tzinfo=timezone.utc) + timedelta(minutes=number),
                   batch='CEB-HISTORY-OTHER', label='Earlier Year Venue')
        # Local Dublin date is 2 July, even though its UTC date is 1 July.
        insert(150, datetime(2026, 7, 1, 23, 15, tzinfo=timezone.utc),
               batch='CEB-HISTORY-OTHER', label='Summer Venue')
        for number in range(151, 154):
            insert(number, datetime(2025, 12, 12, 9, tzinfo=timezone.utc) + timedelta(minutes=number),
                   batch='CEB-HISTORY-OTHER', label='Previous Year Venue')
    return store, inserted


@pytest.fixture
def window(qt, records):
    window = MainWindow(records[0])
    window.timer.stop()
    window.show()
    window.change_page('Sending history')
    qt.processEvents()
    yield window
    window.close()


def choose_period(window, value):
    index = window.history_period.findData(value)
    assert index >= 0
    window.history_period.setCurrentIndex(index)
    window.set_history_period()


def apply_dates(window, start, end):
    choose_period(window, 'custom')
    window.history_start.setText(start)
    window.history_end.setText(end)
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)


def select_message(window, message_id):
    row = next(index for index, message in enumerate(window.history) if message['id'] == message_id)
    window.history_table.selectRow(row)


def snapshot_rows(window):
    with window.store.connect() as db:
        return ([tuple(row) for row in db.execute('SELECT * FROM batches ORDER BY id')],
                [tuple(row) for row in db.execute('SELECT * FROM messages ORDER BY id')])


def test_default_history_loads_only_fifty_current_month_metadata_rows(window):
    assert isinstance(window.history_period, ui.ManualComboBox)
    assert window.history_period.currentData() == 'month'
    assert not window.history_start.isEnabled() and not window.history_end.isEnabled()
    assert window.history_applied == dict(search='', start_date='2026-12-01', end_date='2026-12-31')
    assert window.history_page_size == 50 and window.history_offset == 0
    assert len(window.history) == window.history_table.rowCount() == 50
    assert all(message['customer_name'].startswith('Current Venue') for message in window.history)
    assert not window.history_previous.isEnabled() and window.history_next.isEnabled()
    summary = window.history_summary.text()
    assert '125' in summary and '50' in summary
    assert window.history_table.horizontalHeaderItem(0).text().startswith('Last updated')
    assert not window.history_cancel_button.isEnabled() and not window.sent_repair_button.isEnabled()


def test_startup_and_history_render_use_bounded_apis_without_loading_batch_manifests(qt, records, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Rendering an unselected history page loaded all history or a complete batch')

    monkeypatch.setattr(Service, 'history', forbidden)
    monkeypatch.setattr(Service, 'list_batches', forbidden)
    monkeypatch.setattr(Service, 'get_batch', forbidden)
    calls = []
    original = Service.history_page

    def page(self, *args, **kwargs):
        calls.append((args, kwargs))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Service, 'history_page', page)
    window = MainWindow(records[0])
    try:
        window.timer.stop()
        window.change_page('Sending history')
        window.refresh_status()
        assert calls and all(kwargs.get('limit') == 50 for _args, kwargs in calls)
        assert len(window.history) == 50
        assert len(window.batches) == 2
    finally:
        window.close()


def test_next_previous_pages_have_no_repeats_and_respect_boundaries(window):
    pages = [[message['id'] for message in window.history]]
    for offset, size, has_next in ((50, 50, True), (100, 25, False)):
        QTest.mouseClick(window.history_next, Qt.MouseButton.LeftButton)
        assert window.history_offset == offset
        assert len(window.history) == size
        assert window.history_previous.isEnabled()
        assert window.history_next.isEnabled() is has_next
        pages.append([message['id'] for message in window.history])
    assert len({message_id for page in pages for message_id in page}) == 125
    # Calling a page action at its boundary must not move onto an empty page.
    window.next_history_page()
    assert window.history_offset == 100 and len(window.history) == 25
    for expected in (50, 0):
        QTest.mouseClick(window.history_previous, Qt.MouseButton.LeftButton)
        assert window.history_offset == expected and len(window.history) == 50
    window.previous_history_page()
    assert window.history_offset == 0 and not window.history_previous.isEnabled()
    assert [message['id'] for message in window.history] == pages[0]


@pytest.mark.parametrize(('period', 'total'), [('today', 125), ('last_month', 21), ('year', 151), ('all', 154)])
def test_date_presets_show_the_requested_period_and_reset_page(window, period, total):
    window.next_history_page()
    assert window.history_offset == 50
    choose_period(window, period)
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    assert window.history_offset == 0
    assert len(window.history) == min(total, 50)
    assert str(total) in window.history_summary.text()
    assert not window.history_start.isEnabled() and not window.history_end.isEnabled()
    if period == 'all':
        assert window.history_applied['start_date'] is None
        assert window.history_applied['end_date'] is None


def test_custom_dates_filter_inclusive_dublin_days_and_display_local_time(window):
    before = snapshot_rows(window)
    apply_dates(window, '2026-07-02', '2026-07-02')
    assert window.history_start.isEnabled() and window.history_end.isEnabled()
    assert [message['id'] for message in window.history] == ['history-0150']
    assert window.history_applied == dict(search='', start_date='2026-07-02', end_date='2026-07-02')
    assert '02 Jul 2026' in window.history_table.item(0, 0).text()
    assert '00:15' in window.history_table.item(0, 0).text()
    assert not window.history_next.isEnabled() and not window.history_previous.isEnabled()
    assert snapshot_rows(window) == before


@pytest.mark.parametrize(('start', 'end'), [
    ('2026-12-99', '2026-12-31'), ('14/12/2026', '2026-12-31'),
    ('', '2026-12-31'), ('2026-12-10', ''), ('2026-12-31', '2026-12-01'),
])
def test_invalid_custom_dates_warn_without_querying_or_changing_applied_results(window, monkeypatch, start, end):
    apply_dates(window, '2026-12-01', '2026-12-31')
    selected_id = window.history[2]['id']
    select_message(window, selected_id)
    before = snapshot_rows(window)
    history_ids = [message['id'] for message in window.history]
    applied = dict(window.history_applied)
    warnings = []
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: warnings.append(args[-1]))
    monkeypatch.setattr(window.svc, 'history_page', lambda *args, **kwargs: pytest.fail('Invalid dates reached the history query'))
    window.history_start.setText(start)
    window.history_end.setText(end)
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    assert warnings
    assert window.history_applied == applied
    assert [message['id'] for message in window.history] == history_ids
    assert window.selected_history_message()['id'] == selected_id
    assert snapshot_rows(window) == before


def test_search_applies_explicitly_and_resets_pagination(window):
    window.next_history_page()
    window.history_search.setText('Invoice run current')
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    assert window.history_offset == 0
    assert len(window.history) == 50
    assert '63' in window.history_summary.text()
    assert all(message['subject'] == 'Invoice run current' for message in window.history)
    assert window.history_applied['search'] == 'Invoice run current'
    QTest.mouseClick(window.history_next, Qt.MouseButton.LeftButton)
    assert window.history_offset == 50 and len(window.history) == 13
    window.history_search.clear()
    QTest.keyClick(window.history_search, Qt.Key.Key_Return)
    assert window.history_offset == 0 and len(window.history) == 50
    assert '125' in window.history_summary.text()


def test_timer_refresh_and_paging_keep_applied_filters_while_user_is_typing(window):
    apply_dates(window, '2026-12-01', '2026-12-31')
    window.next_history_page()
    applied = dict(window.history_applied)
    page_ids = [message['id'] for message in window.history]
    window.history_search.setText('An unfinished search that matches nothing')
    window.history_start.setText('2026-12-')
    window.refresh_status()
    assert window.history_applied == applied and window.history_offset == 50
    assert [message['id'] for message in window.history] == page_ids
    window.next_history_page()
    assert window.history_applied == applied and window.history_offset == 100
    assert len(window.history) == 25
    window.previous_history_page()
    assert [message['id'] for message in window.history] == page_ids


def test_month_preset_rolls_forward_after_midnight_without_applying_unfinished_search(window, monkeypatch):
    window.history_search.setText('Invoice run current')
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    window.next_history_page()
    window.history_search.setText('An unfinished search')
    monkeypatch.setitem(globals(), 'NOW', datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc))
    window.refresh_status()
    assert window.history_applied == dict(search='Invoice run current', start_date='2027-01-01', end_date='2027-01-31')
    assert window.history_offset == 0 and not window.history
    assert window.history_search.text() == 'An unfinished search'
    assert window.history_start.text() == '2027-01-01' and window.history_end.text() == '2027-01-31'


def test_custom_dates_remain_applied_across_midnight_and_global_refresh(window, monkeypatch):
    apply_dates(window, '2026-11-01', '2026-11-30')
    ids = [message['id'] for message in window.history]
    window.history_search.setText('Unfinished search')
    window.history_start.setText('2026-11-')
    monkeypatch.setitem(globals(), 'NOW', datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc))
    window.refresh()
    assert window.history_applied == dict(search='', start_date='2026-11-01', end_date='2026-11-30')
    assert [message['id'] for message in window.history] == ids
    assert len(window.history) == 21
    assert window.history_search.text() == 'Unfinished search' and window.history_start.text() == '2026-11-'


def test_identity_is_preserved_on_refresh_and_cleared_outside_page_or_filter(window):
    # Delivered first row supports Sent-copy repair; its batch also has waiting emails.
    select_message(window, 'history-0000')
    assert window.history_cancel_button.isEnabled() and window.sent_repair_button.isEnabled()
    window.refresh_history(apply_filters=False)
    assert window.selected_history_message()['id'] == 'history-0000'
    assert json.loads(window.history_text.toPlainText())['id'] == 'history-0000'
    window.next_history_page()
    assert window.selected_history_message() is None
    assert window.history_text.toPlainText() == ''
    assert not window.history_cancel_button.isEnabled() and not window.sent_repair_button.isEnabled()
    select_message(window, window.history[5]['id'])
    window.history_search.setText('No matching record exists')
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    assert window.history_offset == 0 and window.history_table.rowCount() == 0
    assert not window.history_table.selectedItems() and window.selected_history_message() is None
    assert window.history_text.toPlainText() == ''
    assert not window.history_cancel_button.isEnabled() and not window.sent_repair_button.isEnabled()
    assert not window.history_previous.isEnabled() and not window.history_next.isEnabled()


def test_export_writes_every_applied_filtered_record_not_only_visible_page(window, tmp_path, monkeypatch):
    window.history_search.setText('Invoice run current')
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    window.next_history_page()
    assert len(window.history) == 13
    # Unapplied changes must not silently alter the export's scope.
    window.history_search.setText('Unsubmitted different search')
    path = tmp_path / 'filtered.csv'
    monkeypatch.setattr(ui.QFileDialog, 'getSaveFileName', lambda *args: (str(path), 'CSV (*.csv)'))
    action = next(button for button in window.findChildren(QPushButton) if button.text() == 'Export filtered CSV')
    QTest.mouseClick(action, Qt.MouseButton.LeftButton)
    with path.open(newline='', encoding='utf-8-sig') as file:
        exported = list(csv.DictReader(file))
    assert len(exported) == 63
    assert all(row['subject'] == 'Invoice run current' for row in exported)
    assert all(row['updated_at'].startswith('2026-12-14') for row in exported)
    assert len({row['message_id'] for row in exported}) == 63
    assert window.history_offset == 50 and len(window.history) == 13


def test_cancel_still_confirms_the_whole_selected_batch_across_dates_and_pages(window, monkeypatch):
    window.history_search.setText('Current Venue 001')
    QTest.mouseClick(window.history_apply, Qt.MouseButton.LeftButton)
    assert [message['id'] for message in window.history] == ['history-0001']
    select_message(window, 'history-0001')
    action = window.history_cancel_button
    assert action.objectName() == 'danger' and action.isEnabled()
    choose_period(window, 'custom')
    applied = dict(window.history_applied)
    window.history_start.setText('2026-12-')
    window.history_search.setText('An unfinished search')
    confirmations = []

    def decline(_owner, batch):
        confirmations.append(batch)
        return False

    monkeypatch.setattr(ui, 'confirm_cancel', decline)
    before = snapshot_rows(window)
    QTest.mouseClick(action, Qt.MouseButton.LeftButton)
    assert snapshot_rows(window) == before
    assert len(confirmations) == 1
    confirmed = confirmations[0]
    assert confirmed['id'] == 'CEB-HISTORY-TARGET'
    assert len(confirmed['messages']) == 126
    assert any(message['id'] == 'history-0125' for message in confirmed['messages'])
    monkeypatch.setattr(ui, 'confirm_cancel', lambda _owner, batch: batch['id'] == confirmed['id'])
    QTest.mouseClick(action, Qt.MouseButton.LeftButton)
    target = window.svc.get_batch('CEB-HISTORY-TARGET')['messages']
    other = window.svc.get_batch('CEB-HISTORY-OTHER')['messages']
    assert next(message for message in target if message['id'] == 'history-0000')['state'] == 'accepted'
    assert all(message['state'] == 'cancelled' for message in target if message['id'] != 'history-0000')
    assert all(message['state'] == 'queued' for message in other)
    assert not action.isEnabled()
    assert window.history_applied == applied
    assert window.history_start.text() == '2026-12-' and window.history_search.text() == 'An unfinished search'
    assert window.selected_history_message()['id'] == 'history-0001'
    assert json.loads(window.history_text.toPlainText())['state'] == 'cancelled'
