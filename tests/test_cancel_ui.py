import json
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from ceb_emailer import ui
from ceb_emailer.storage import Store
from ceb_emailer.ui import MainWindow


@pytest.fixture(scope='module')
def qt():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def window(qt, tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Cancellation UI tests must never deliver email or start a worker')
    monkeypatch.setattr('smtplib.SMTP', forbidden)
    monkeypatch.setattr('smtplib.SMTP_SSL', forbidden)
    monkeypatch.setattr(ui, 'run_once', forbidden)
    monkeypatch.setattr(ui.QMessageBox, 'information', lambda *args: None)
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: pytest.fail(str(args[-1])))
    window = MainWindow(Store(tmp_path / 'data'))
    window.timer.stop()
    for number in range(1, 6):
        window.svc.save_customer(dict(
            id=f'TEST-{number}', name=f'Fictional Venue {number}',
            to=[f'venue{number}@example.com'],
        ))
    window.show()
    qt.processEvents()
    yield window
    window.close()


def prepare(window, number=3, label='Cancellation test'):
    return window.svc.prepare_batch(
        [f'TEST-{index}' for index in range(1, number + 1)],
        label, 'Hello {customer_name},\nFictional test only.',
    )


def set_states(window, batch, states):
    with window.store.connect() as db:
        for message, state in zip(batch['messages'], states):
            db.execute('UPDATE messages SET state=? WHERE id=?', (state, message['id']))
    return window.svc.get_batch(batch['id'])


def states(window, batch):
    return [message['state'] for message in window.svc.get_batch(batch['id'])['messages']]


def select_history(window, message_id):
    row = next(index for index, message in enumerate(window.history) if message['id'] == message_id)
    window.history_table.selectRow(row)


def select_batch(window, batch_id):
    row = next(index for index, batch in enumerate(window.batches) if batch['id'] == batch_id)
    window.batch_table.selectRow(row)


def answer_confirmation(qt, trigger, response, batch_id, during_modal=None):
    errors = []
    seen = []

    def answer():
        dialog = qt.activeModalWidget()
        try:
            assert isinstance(dialog, QMessageBox)
            assert dialog.icon() == QMessageBox.Icon.Question
            assert batch_id in dialog.text() + dialog.informativeText()
            keep = next(button for button in dialog.buttons() if button.text() == 'Keep emails')
            cancel = next(button for button in dialog.buttons() if button.text() == 'Cancel remaining emails')
            assert dialog.defaultButton() == keep
            assert dialog.escapeButton() == keep
            assert dialog.buttonRole(cancel) == QMessageBox.ButtonRole.DestructiveRole
            assert cancel.objectName() == 'danger'
            seen.append(dialog.text() + dialog.informativeText())
            if during_modal:
                during_modal()
            if response == 'default':
                QTest.keyClick(dialog, Qt.Key.Key_Return)
            elif response == 'escape':
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
            else:
                QTest.mouseClick(cancel, Qt.MouseButton.LeftButton)
        except BaseException as error:
            errors.append(error)
            if dialog:
                dialog.reject()

    QTimer.singleShot(0, answer)
    trigger()
    qt.processEvents()
    if errors:
        raise errors[0]
    assert len(seen) == 1
    return seen[0]


def test_history_cancel_is_explicit_and_cancels_waiting_messages_outside_search(qt, window):
    batch = set_states(window, prepare(window, 5), ['review', 'queued', 'overdue', 'accepted', 'sending'])
    other = prepare(window, 1, 'Another untouched batch')
    window.change_page('Sending history')
    window.history_search.setText('Fictional Venue 2')
    window.refresh_history()
    assert len(window.history) == 1
    select_history(window, batch['messages'][1]['id'])
    action = window.history_cancel_button
    assert action.objectName() == 'danger' and action.isEnabled()
    for response in ('default', 'escape'):
        answer_confirmation(qt, lambda: QTest.mouseClick(action, Qt.MouseButton.LeftButton), response, batch['id'])
        assert states(window, batch) == ['review', 'queued', 'overdue', 'accepted', 'sending']
    answer_confirmation(qt, lambda: QTest.mouseClick(action, Qt.MouseButton.LeftButton), 'cancel', batch['id'])
    assert states(window, batch) == ['cancelled', 'cancelled', 'cancelled', 'accepted', 'sending']
    assert states(window, other) == ['review']
    assert not action.isEnabled()
    assert json.loads(window.history_text.toPlainText())['state'] == 'cancelled'


def test_history_confirmation_keeps_captured_batch_if_refresh_changes_selection(qt, window):
    target = prepare(window, 2, 'Original cancellation target')
    other = prepare(window, 1, 'Different batch selected later')
    window.change_page('Sending history')
    select_history(window, target['messages'][0]['id'])

    def change_selection():
        window.refresh_history()
        select_history(window, other['messages'][0]['id'])

    answer_confirmation(qt, window.cancel_history_selected, 'cancel', target['id'], change_selection)
    assert states(window, target) == ['cancelled', 'cancelled']
    assert states(window, other) == ['review']


def test_scheduled_batch_cancel_uses_same_safe_red_confirmation(qt, window):
    batch = prepare(window, 2)
    window.svc.approve_batch(batch['id'], batch['review_digest'])
    window.change_page('Scheduled batches')
    select_batch(window, batch['id'])
    action = window.batch_cancel_button
    assert action.objectName() == 'danger' and action.isEnabled()
    for response in ('default', 'escape'):
        answer_confirmation(qt, lambda: QTest.mouseClick(action, Qt.MouseButton.LeftButton), response, batch['id'])
        assert states(window, batch) == ['queued', 'queued']
    answer_confirmation(qt, lambda: QTest.mouseClick(action, Qt.MouseButton.LeftButton), 'cancel', batch['id'])
    assert states(window, batch) == ['cancelled', 'cancelled']
    assert not action.isEnabled()


def test_scheduled_confirmation_keeps_captured_batch_after_new_selection(qt, window):
    target = prepare(window, 2, 'Scheduled target')
    other = prepare(window, 1, 'Other scheduled batch')
    window.change_page('Scheduled batches')
    select_batch(window, target['id'])
    answer_confirmation(
        qt, window.cancel_selected, 'cancel', target['id'],
        lambda: select_batch(window, other['id']),
    )
    assert states(window, target) == ['cancelled', 'cancelled']
    assert states(window, other) == ['review']


def test_history_refresh_tracks_message_identity_and_clears_removed_selection(window):
    original = prepare(window, 2, 'Original history')
    window.change_page('Sending history')
    message_id = original['messages'][1]['id']
    select_history(window, message_id)
    prepare(window, 3, 'New history before selected row')
    window.refresh_history()
    row = window.history_table.currentRow()
    assert row >= 3
    assert window.history[row]['id'] == message_id
    assert json.loads(window.history_text.toPlainText())['id'] == message_id
    assert window.history_cancel_button.isEnabled()
    window.history_search.setText('No result can contain this phrase')
    window.refresh_history()
    assert not window.history_table.selectedItems()
    assert window.history_text.toPlainText() == ''
    assert not window.history_cancel_button.isEnabled()
    assert not window.sent_repair_button.isEnabled()
    window.history_search.clear()
    window.refresh_history()
    assert not window.history_table.selectedItems()
    assert not window.history_cancel_button.isEnabled()


def test_batch_refresh_tracks_batch_identity_and_clear_selection_disables_cancel(window):
    original = prepare(window, 2, 'Original batch')
    window.change_page('Scheduled batches')
    select_batch(window, original['id'])
    prepare(window, 1, 'Newer batch')
    window.refresh_batches()
    assert window.batch_table.currentRow() == 1
    assert window.selected_batch()['id'] == original['id']
    assert window.batch_cancel_button.isEnabled()
    window.batch_table.clearSelection()
    assert not window.batch_cancel_button.isEnabled()
    window.refresh_batches()
    assert not window.batch_table.selectedItems()
    assert not window.batch_cancel_button.isEnabled()


def test_cancel_availability_uses_entire_batch_and_requires_selected_row(window):
    terminal = set_states(window, prepare(window, 5, 'Terminal only'), ['accepted', 'partial', 'failed', 'uncertain', 'cancelled'])
    pending = set_states(window, prepare(window, 2, 'Partly complete'), ['accepted', 'queued'])
    window.change_page('Sending history')
    assert not window.history_cancel_button.isEnabled()
    select_history(window, terminal['messages'][0]['id'])
    assert not window.history_cancel_button.isEnabled()
    # An already delivered row still identifies the batch containing a waiting email.
    select_history(window, pending['messages'][0]['id'])
    assert window.history_cancel_button.isEnabled()
    window.history_table.clearSelection()
    assert not window.history_cancel_button.isEnabled()
    assert window.history_text.toPlainText() == ''
    window.change_page('Scheduled batches')
    assert not window.batch_cancel_button.isEnabled()
    select_batch(window, terminal['id'])
    assert not window.batch_cancel_button.isEnabled()
    select_batch(window, pending['id'])
    assert window.batch_cancel_button.isEnabled()
