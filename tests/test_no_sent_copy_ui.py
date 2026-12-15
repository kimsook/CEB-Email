import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import threading
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ceb_emailer import delivery, mail, ui
from ceb_emailer.service import Service
from ceb_emailer.storage import Store
from ceb_emailer.ui import MainWindow, ReviewDialog


@pytest.fixture(scope='module')
def qt():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('A settings or display test attempted transport, credentials or delivery')
    for module, name in ((mail, '_open_smtp'), (mail, '_open_imap'), (mail, '_secure_backend'),
                         (mail.smtplib, 'SMTP'), (mail.smtplib, 'SMTP_SSL'),
                         (mail.imaplib, 'IMAP4_SSL'), (ui, 'run_once'), (delivery, 'run_once'),
                         (ui, 'test_connections'), (ui, 'save_password'), (ui, 'repair_sent_copies')):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr(ui.QMessageBox, 'information', lambda *args: None)
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: None)


def select_policy(window, value):
    combo = window.settings_widgets['sent_policy']
    index = combo.findData(value)
    assert index >= 0
    combo.setCurrentIndex(index)


def seed_service(tmp_path, *, policy='append', folder='Sent'):
    store = Store(tmp_path / 'data')
    svc = Service(store)
    svc.seed_demo()
    svc.save_settings({'sent_policy': policy, 'sent_folder': folder})
    return store, svc


def frozen_rows(store, batch_id):
    with store.connect() as db:
        return (tuple(db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()),
                [tuple(row) for row in db.execute('SELECT * FROM messages WHERE batch_id=? ORDER BY rowid', (batch_id,))])


def wait_for(qt, condition):
    deadline = time.monotonic() + 4
    while not condition() and time.monotonic() < deadline:
        qt.processEvents()
        time.sleep(.005)
    assert condition()
    qt.processEvents()


def test_settings_offer_two_plain_mailbox_copy_choices(qt, tmp_path):
    window = MainWindow(Store(tmp_path))
    try:
        combo = window.settings_widgets['sent_policy']
        assert isinstance(combo, ui.ManualComboBox)
        assert [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())] == [
            ('Save a copy in my mailbox’s Sent folder', 'append'),
            ('Don’t save a copy in my mailbox', 'none'),
        ]
        assert combo.parentWidget().layout().labelForField(combo).text() == 'Mailbox Sent copies'
        assert combo.findData('provider') == -1
    finally:
        window.close()


def test_none_can_be_saved_and_reopened_without_a_sent_folder_or_imap_server(qt, tmp_path):
    store, svc = seed_service(tmp_path, folder='')
    window = MainWindow(store)
    try:
        select_policy(window, 'none')
        window.settings_widgets['imap_host'].setText('')
        assert not window.settings_widgets['sent_folder'].isEnabled()
        window.save_settings()
        assert store.settings()['sent_policy'] == 'none'
        assert store.settings()['sent_folder'] == ''
        assert store.settings()['imap_host'] == ''
        assert not window.jobs and window.password.text() == ''
    finally:
        window.close()
    reopened = MainWindow(Store(store.root))
    try:
        assert reopened.settings_widgets['sent_policy'].currentData() == 'none'
        assert not reopened.settings_widgets['sent_folder'].isEnabled()
        batch = reopened.svc.prepare_batch(['DEMO-001'], 'Fictional test', 'Hello', delivery_mode='live')
        assert batch['config']['sent_policy'] == 'none'
        assert batch['messages'][0]['sent_state'] == 'skipped'
        assert not batch['messages'][0]['errors']
        assert reopened.svc.check_batch(batch['id'], batch['review_digest'])['ok']
        assert not reopened.jobs
    finally:
        reopened.close()


def test_copy_toggle_retains_the_chosen_folder_including_after_save(qt, tmp_path):
    store, _svc = seed_service(tmp_path, folder='Sent Items')
    window = MainWindow(store)
    try:
        folder = window.settings_widgets['sent_folder']
        assert folder.isEnabled() and folder.currentText() == 'Sent Items'
        select_policy(window, 'none')
        assert not folder.isEnabled() and folder.currentText() == 'Sent Items'
        select_policy(window, 'append')
        assert folder.isEnabled() and folder.currentText() == 'Sent Items'
        select_policy(window, 'none')
        window.save_settings()
        assert store.settings()['sent_folder'] == 'Sent Items'
    finally:
        window.close()
    reopened = MainWindow(Store(store.root))
    try:
        folder = reopened.settings_widgets['sent_folder']
        assert not folder.isEnabled() and folder.currentText() == 'Sent Items'
        select_policy(reopened, 'append')
        assert folder.isEnabled() and folder.currentText() == 'Sent Items'
    finally:
        reopened.close()


def test_switching_back_to_copy_requires_a_sent_folder_for_a_new_review(qt, tmp_path):
    store, _svc = seed_service(tmp_path, policy='none', folder='')
    window = MainWindow(store)
    try:
        select_policy(window, 'append')
        assert window.settings_widgets['sent_folder'].isEnabled()
        window.save_settings()
        batch = window.svc.prepare_batch(['DEMO-001'], 'Fictional test', 'Hello', delivery_mode='live')
        review = ReviewDialog(window, batch)
        try:
            assert any('Sent folder' in error for error in batch['messages'][0]['errors'])
            assert not review.send_button.isEnabled() and not review.schedule_button.isEnabled()
            assert not window.svc.check_batch(batch['id'], batch['review_digest'])['ok']
        finally:
            review.close()
        select_policy(window, 'none')
        window.save_settings()
        replacement = window.svc.prepare_batch(['DEMO-001'], 'Fictional test', 'Hello', delivery_mode='live')
        assert not replacement['messages'][0]['errors']
        assert window.svc.check_batch(replacement['id'], replacement['review_digest'])['ok']
        # A settings change cannot repair an already frozen, incomplete review.
        assert window.svc.get_batch(batch['id'])['config']['sent_policy'] == 'append'
        assert window.svc.get_batch(batch['id'])['messages'][0]['errors']
    finally:
        window.close()


@pytest.mark.parametrize('smtp_state', ['review', 'queued', 'accepted', 'partial', 'failed', 'uncertain', 'cancelled'])
def test_no_copy_label_is_independent_of_smtp_result_and_cannot_be_repaired(qt, tmp_path, smtp_state):
    store, svc = seed_service(tmp_path, policy='none', folder='')
    batch = svc.prepare_batch(['DEMO-001'], 'Fictional test', 'Hello', delivery_mode='live')
    message_id = batch['messages'][0]['id']
    # Display representative stored outcomes without invoking a delivery worker.
    with store.connect() as db:
        db.execute('UPDATE messages SET state=? WHERE id=?', (smtp_state, message_id))
    window = MainWindow(store)
    review = ReviewDialog(window, svc.get_batch(batch['id']))
    before = frozen_rows(store, batch['id'])
    try:
        expected = ui.STATE_NAMES[smtp_state]
        assert review.grid.item(0, 9).text() == expected + ' / Mailbox copy not requested'
        window.change_page('Sending history')
        window.history_table.selectRow(0)
        qt.processEvents()
        assert window.history_table.item(0, 5).text() == expected
        assert window.history_table.item(0, 6).text() == 'Mailbox copy not requested'
        assert not window.sent_repair_button.isEnabled()
        with pytest.raises(ValueError):
            window.repair_selected_sent()
        assert not window.jobs and frozen_rows(store, batch['id']) == before
    finally:
        review.close()
        window.close()


def test_legacy_provider_is_displayed_without_an_implicit_migration_and_old_reviews_stay_frozen(qt, tmp_path):
    store, svc = seed_service(tmp_path, policy='provider', folder='Original Sent')
    batch = svc.prepare_batch(['DEMO-001'], 'Old reviewed message', 'Hello', delivery_mode='live')
    before = frozen_rows(store, batch['id'])
    settings_before = store.settings()
    window = MainWindow(store)
    try:
        assert window.settings_widgets['sent_policy'].currentData() == 'none'
        assert not window.settings_widgets['sent_folder'].isEnabled()
        assert window.settings_widgets['sent_folder'].currentText() == 'Original Sent'
        assert store.settings() == settings_before
        assert store.settings()['sent_policy'] == 'provider'
        assert frozen_rows(store, batch['id']) == before
        window.load_settings()
        assert store.settings() == settings_before
        window.save_settings()
        assert store.settings()['sent_policy'] == 'none'
        assert frozen_rows(store, batch['id']) == before
        old = svc.get_batch(batch['id'])
        assert old['config']['sent_policy'] == 'provider' and old['config']['sent_folder'] == 'Original Sent'
        assert old['review_digest'] == batch['review_digest']
        assert svc.check_batch(old['id'], old['review_digest'])['ok']
        new = svc.prepare_batch(['DEMO-001'], 'New reviewed message', 'Hello', delivery_mode='live')
        assert new['config']['sent_policy'] == 'none' and new['messages'][0]['sent_state'] == 'skipped'
        assert not window.jobs
    finally:
        window.close()


def test_smtp_only_connection_test_needs_no_imap_and_does_not_save_the_draft(qt, tmp_path, monkeypatch):
    store, _svc = seed_service(tmp_path, policy='none', folder='')
    window = MainWindow(store)
    window.change_page('Settings')
    window.show()
    window.settings_widgets['username'].setText('owner@example.net')
    window.settings_widgets['from_address'].setText('owner@example.net')
    window.settings_widgets['smtp_host'].setText('smtp.example.net')
    window.settings_widgets['imap_host'].setText('')
    window.settings_scroll.ensureWidgetVisible(window.test_connection_button)
    qt.processEvents()
    saved_settings = store.settings()
    started, release = threading.Event(), threading.Event()
    calls, messages = [], []

    def smtp_only_check(config, *, progress, password):
        calls.append((config, password))
        progress('Checking SMTP login')
        started.set()
        if not release.wait(3):
            raise RuntimeError('Test release timed out')
        return {'ok': True, 'smtp': True, 'imap': None, 'imap_skipped': True, 'folders': [],
                'detail': 'SMTP authentication succeeded. IMAP is not needed while mailbox copies are off.'}

    monkeypatch.setattr(ui, 'test_connections', smtp_only_check)
    monkeypatch.setattr(ui.QMessageBox, 'information', lambda parent, title, text: messages.append((title, text)))
    try:
        assert window.test_connection_button.text() == 'Test email connection'
        assert not window.settings_widgets['sent_folder'].isEnabled()
        QTest.mouseClick(window.test_connection_button, Qt.MouseButton.LeftButton)
        wait_for(qt, lambda: started.is_set() and 'Checking SMTP login' in window.connection_result.toPlainText())
        assert window.connection_test_running and not window.test_connection_button.isEnabled()
        assert not window.save_settings_button.isEnabled() and len(window.jobs) == 1
        window.test_account()
        assert len(calls) == 1
        config, password = calls[0]
        assert config['mode'] == 'live_test' and config['sent_policy'] == 'none'
        assert config['username'] == 'owner@example.net' and config['smtp_host'] == 'smtp.example.net'
        assert config['imap_host'] == '' and config['sent_folder'] == '' and password is None
        release.set()
        wait_for(qt, lambda: not window.jobs)
        assert not window.connection_test_running
        assert window.test_connection_button.isEnabled() and window.save_settings_button.isEnabled()
        assert window.test_connection_button.text() == 'Test email connection'
        assert messages[0][0] == 'Connection test succeeded'
        summary = window.connection_result.toPlainText()
        assert 'SMTP login: OK' in summary
        assert 'IMAP: Not needed — mailbox copies are off' in summary
        assert 'No email was sent' in summary
        assert 'FAILED' not in summary and 'Select the existing Sent folder' not in summary
        assert store.settings() == saved_settings
        assert window.settings_widgets['username'].text() == 'owner@example.net'
        assert window.settings_widgets['sent_folder'].currentText() == ''
        select_policy(window, 'append')
        assert window.test_connection_button.text() == 'Test connection and find Sent folder'
        assert window.settings_widgets['sent_folder'].isEnabled()
        with pytest.raises(ValueError):
            window.test_account()
        assert len(calls) == 1 and not window.jobs
        assert store.settings() == saved_settings
    finally:
        release.set()
        wait_for(qt, lambda: not window.jobs)
        window.close()
