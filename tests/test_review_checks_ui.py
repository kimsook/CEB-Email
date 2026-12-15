import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QLabel,QMessageBox

from ceb_emailer import delivery,mail,ui
from ceb_emailer.service import Service
from ceb_emailer.storage import Store
from ceb_emailer.ui import MainWindow,ReviewDialog


@pytest.fixture(scope='module')
def qt():
    yield QApplication.instance() or QApplication([])


def wait_for(qt,condition):
    deadline=time.monotonic()+4
    while not condition() and time.monotonic()<deadline:
        qt.processEvents()
        time.sleep(.005)
    assert condition()
    qt.processEvents()


def stored_state(store):
    with store.connect() as db:
        return {name:[tuple(row) for row in db.execute('SELECT * FROM '+name+' ORDER BY rowid')]
                for name in ('settings','customers','templates','batches','messages','approvals','worker_state','preferences')}


def block_external_actions(monkeypatch,window,*,approval=True):
    calls=[]
    def forbidden(*args,**kwargs):
        calls.append(True)
        raise AssertionError('The local check attempted a network, credential or delivery action')
    for module,name in ((mail,'_open_smtp'),(mail,'_open_imap'),(mail,'_secure_backend'),
                        (mail.smtplib,'SMTP'),(mail.smtplib,'SMTP_SSL'),(mail.imaplib,'IMAP4_SSL'),
                        (ui,'run_once'),(delivery,'run_once'),(ui,'test_connections'),(ui,'save_password')):
        monkeypatch.setattr(module,name,forbidden)
    if approval:
        monkeypatch.setattr(window.svc,'approve_batch',forbidden)
        monkeypatch.setattr(window.svc,'reapprove_overdue',forbidden)
        monkeypatch.setattr(window,'run_queue',forbidden)
    return calls


def capture_messages(monkeypatch):
    messages=[]
    def show(dialog):
        messages.append((dialog.windowTitle(),dialog.text(),dialog.informativeText(),dialog.detailedText()))
        return QMessageBox.StandardButton.Ok
    monkeypatch.setattr(ui.QMessageBox,'exec',show)
    monkeypatch.setattr(ui.QMessageBox,'warning',lambda parent,title,text:messages.append((title,text,'','')))
    monkeypatch.setattr(ui.QMessageBox,'information',lambda parent,title,text:messages.append((title,text,'','')))
    return messages


def prepared_review(tmp_path,*,sent_folder='Sent'):
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.seed_demo()
    svc.save_settings({'sent_folder':sent_folder})
    window=MainWindow(store)
    attachment=Path(__file__).parents[1]/'examples'/'Invoices'/'DEMO-1001.pdf'
    batch=window.svc.prepare_batch([customer['id'] for customer in svc.customers()],
                                   'For {customer_name}','Hello {greeting_name}',
                                   shared_paths=[attachment],delivery_mode='live')
    review=ReviewDialog(window,batch)
    review.show()
    return window,review


@pytest.mark.parametrize('saved_mode',['mock','live_test'])
def test_new_composer_review_sends_real_email_only_after_approval(qt,tmp_path,monkeypatch,saved_mode):
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.seed_demo()
    svc.save_settings({'mode':saved_mode,'sent_folder':'Sent','allowlist':['unused@example.net']})
    window=MainWindow(store)
    before=svc.settings()
    calls=block_external_actions(monkeypatch,window)
    batches=[]
    class InspectReview:
        def __init__(self,parent,batch):
            batches.append(batch)
        def exec(self):
            return 0
    monkeypatch.setattr(ui,'ReviewDialog',InspectReview)
    parts=window.composers[False]
    parts['audience'].item(0).setCheckState(Qt.CheckState.Checked)
    parts['subject'].setText('Fictional test')
    parts['body'].setPlainText('Hello {greeting_name}')
    try:
        assert 'dummy' not in parts
        window.prepare(parts)
        assert len(batches)==1 and batches[0]['config']['mode']=='live'
        assert batches[0]['status']=='review' and not batches[0]['dummy']
        assert all(message['state']=='review' for message in batches[0]['messages'])
        assert svc.settings()==before and not calls
        with store.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0]==0
    finally:
        window.close()


def test_dummy_run_checks_every_snapshot_asynchronously_without_sending_or_writing(qt,tmp_path,monkeypatch):
    window,review=prepared_review(tmp_path)
    notices=capture_messages(monkeypatch)
    calls=block_external_actions(monkeypatch,window)
    before=stored_state(window.store)
    reports=[]
    started,release=threading.Event(),threading.Event()
    check=window.svc.check_batch
    def delayed_check(batch_id,review_digest):
        started.set()
        if not release.wait(3):
            raise RuntimeError('Test release timed out')
        report=check(batch_id,review_digest)
        reports.append(report)
        return report
    monkeypatch.setattr(window.svc,'check_batch',delayed_check)
    try:
        review.grid.selectRow(1)  # The selected preview must not limit the check.
        QTest.mouseClick(review.dummy_run_button,Qt.MouseButton.LeftButton)
        wait_for(qt,started.is_set)
        assert review.check_running and not review.dummy_run_button.isEnabled()
        assert not review.send_button.isEnabled() and not review.schedule_button.isEnabled()
        review.dummy_run()  # A second invocation cannot start a second worker.
        assert len(window.jobs)==1
        release.set()
        wait_for(qt,lambda:not window.jobs)
        assert len(reports)==1 and reports[0]['ok']
        assert reports[0]['checked_messages']==reports[0]['message_count']==3
        assert {message['id'] for message in reports[0]['messages']}=={message['id'] for message in review.batch['messages']}
        assert reports[0]['attachment_count']==3
        assert '3 of 3 emails checked' in review.dummy_result.text()
        assert 'No email sent or queued' in review.dummy_result.text()
        assert notices[0][0]=='Dummy run complete'
        assert 'cannot confirm' in notices[0][2] and 'mailbox exists' in notices[0][2]
        assert not review.check_running and review.dummy_run_button.isEnabled()
        assert review.send_button.isEnabled() and review.schedule_button.isEnabled()
        assert not review.ack.isChecked() and stored_state(window.store)==before and not calls
    finally:
        release.set()
        wait_for(qt,lambda:not window.jobs)
        review.close()
        window.close()


def test_incomplete_settings_can_be_checked_but_cannot_be_sent(qt,tmp_path,monkeypatch):
    window,review=prepared_review(tmp_path,sent_folder='')
    notices=capture_messages(monkeypatch)
    calls=block_external_actions(monkeypatch,window)
    before=stored_state(window.store)
    try:
        assert any('Sent folder' in error for message in review.batch['messages'] for error in message['errors'])
        assert not review.send_button.isEnabled() and not review.schedule_button.isEnabled()
        assert review.dummy_run_button.isEnabled()
        QTest.mouseClick(review.dummy_run_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        assert 'Needs attention' in review.dummy_result.text()
        assert '3 of 3 emails checked' in review.dummy_result.text()
        assert notices[0][0]=='Dummy run needs attention' and 'Sent folder' in notices[0][2]
        assert not review.send_button.isEnabled() and not review.schedule_button.isEnabled()
        assert stored_state(window.store)==before and not calls
    finally:
        wait_for(qt,lambda:not window.jobs)
        review.close()
        window.close()


def test_dummy_run_integrity_failure_blocks_sending_until_snapshot_checks_pass(qt,tmp_path,monkeypatch):
    window,review=prepared_review(tmp_path)
    notices=capture_messages(monkeypatch)
    calls=block_external_actions(monkeypatch,window)
    message_id=review.batch['messages'][2]['id']
    with window.store.connect() as db:
        original=db.execute('SELECT raw FROM messages WHERE id=?',(message_id,)).fetchone()['raw']
        db.execute('UPDATE messages SET raw=? WHERE id=?',(original+b'changed saved message',message_id))
    before=stored_state(window.store)
    try:
        assert review.send_button.isEnabled()  # The new check must detect damage outside the selected preview.
        review.grid.selectRow(0)
        QTest.mouseClick(review.dummy_run_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        assert 'Needs attention' in review.dummy_result.text() and '3 of 3 emails checked' in review.dummy_result.text()
        assert 'changed' in notices[0][2]+' '+notices[0][3]
        assert not review.send_button.isEnabled() and not review.schedule_button.isEnabled()
        assert stored_state(window.store)==before and not calls
        with window.store.connect() as db:
            db.execute('UPDATE messages SET raw=? WHERE id=?',(original,message_id))
        QTest.mouseClick(review.dummy_run_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        assert 'Checks passed' in review.dummy_result.text()
        assert review.send_button.isEnabled() and review.schedule_button.isEnabled()
        assert window.svc.get_batch(review.batch['id'])['status']=='review' and not calls
    finally:
        wait_for(qt,lambda:not window.jobs)
        review.close()
        window.close()


def test_send_after_check_still_requires_acknowledgement_and_explicit_confirmation(qt,tmp_path,monkeypatch):
    window,review=prepared_review(tmp_path)
    notices=capture_messages(monkeypatch)
    calls=block_external_actions(monkeypatch,window,approval=False)
    confirmations=[]
    accepted=[False]
    queues=[]
    monkeypatch.setattr(ui,'confirm',lambda parent,title,text:confirmations.append(text) or accepted[0])
    monkeypatch.setattr(window,'run_queue',lambda:queues.append(True))
    try:
        QTest.mouseClick(review.dummy_run_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        QTest.mouseClick(review.send_button,Qt.MouseButton.LeftButton)
        assert 'review confirmation' in notices[-1][1]
        assert not confirmations and window.svc.get_batch(review.batch['id'])['status']=='review'
        review.ack.setChecked(True)
        QTest.mouseClick(review.send_button,Qt.MouseButton.LeftButton)
        assert len(confirmations)==1 and 'Send 3 emails now?' in confirmations[0]
        assert window.svc.get_batch(review.batch['id'])['status']=='review' and not queues
        accepted[0]=True
        QTest.mouseClick(review.send_button,Qt.MouseButton.LeftButton)
        queued=window.svc.get_batch(review.batch['id'])
        assert queued['status']=='queued' and queued['config']['mode']=='live'
        assert all(message['state']=='queued' for message in queued['messages'])
        assert len(queued['approvals'])==1 and queued['approvals'][0]['action']=='send_now'
        assert queues==[True] and not calls
    finally:
        wait_for(qt,lambda:not window.jobs)
        review.close()
        window.close()


def test_saved_connection_and_sent_folder_are_reused_without_retesting(qt,tmp_path,monkeypatch):
    store=Store(tmp_path/'data')
    window=MainWindow(store)
    notices=capture_messages(monkeypatch)
    calls=block_external_actions(monkeypatch,window)
    window.change_page('Settings')
    window.show()
    window.settings_widgets['username'].setText('owner@example.net')
    window.settings_widgets['from_address'].setText('owner@example.net')
    window.settings_widgets['smtp_host'].setText('smtp.example.net')
    window.settings_widgets['imap_host'].setText('imap.example.net')
    window.settings_widgets['sent_folder'].setCurrentText('Saved Sent Items')
    qt.processEvents()
    try:
        assert 'mode' not in window.settings_widgets and 'allowlist' not in window.settings_widgets
        assert window.test_connection_button.text()=='Test connection and find Sent folder'
        QTest.mouseClick(window.save_settings_button,Qt.MouseButton.LeftButton)
        assert notices[-1][0]=='Settings saved'
        saved=store.settings()
        assert saved['sent_folder']=='Saved Sent Items' and not calls and not window.jobs
    finally:
        window.close()
    reopened=MainWindow(Store(store.root))
    try:
        for key in ('username','from_address','smtp_host','imap_host'):
            assert reopened.settings_widgets[key].text()==saved[key]
        assert reopened.settings_widgets['sent_folder'].currentText()=='Saved Sent Items'
        assert reopened.password.text()=='' and 'keep stored password' in reopened.password.placeholderText()
        assert 'saved' in reopened.connection_result.toPlainText().lower()
        assert 'No email' in reopened.connection_result.toPlainText()
        assert not calls and not reopened.jobs
    finally:
        reopened.close()


def test_saved_simulation_stays_labelled_and_checks_its_own_snapshot(qt,tmp_path,monkeypatch):
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.seed_demo()
    batch=svc.prepare_batch(['DEMO-001'],'Legacy simulation','Fictional test')
    svc.save_settings({'mode':'live','sent_folder':'Current Sent'})
    window=MainWindow(store)
    review=ReviewDialog(window,svc.get_batch(batch['id']))
    review.show()
    notices=capture_messages(monkeypatch)
    calls=block_external_actions(monkeypatch,window)
    before=stored_state(store)
    try:
        assert review.send_button.text()=='Run saved simulation'
        assert any('Saved simulation' in label.text() for label in review.findChildren(QLabel))
        QTest.mouseClick(review.dummy_run_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        assert notices[0][0]=='Dummy run complete'
        assert review.batch['config']['mode']=='mock' and review.batch['config']['sent_folder']==''
        assert stored_state(store)==before and not calls
    finally:
        wait_for(qt,lambda:not window.jobs)
        review.close()
        window.close()
