import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

import shutil
import time
from pathlib import Path

import pytest
from pypdf import PdfWriter
from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QDialogButtonBox,QListWidgetItem

from ceb_emailer import mail,ui
from ceb_emailer.service import Service
from ceb_emailer.storage import Store
from ceb_emailer.ui import MainWindow


@pytest.fixture(scope='module')
def qt():
    yield QApplication.instance() or QApplication([])


def wait(qt,window):
    deadline=time.monotonic()+4
    while window.jobs and time.monotonic()<deadline:
        qt.processEvents()
        time.sleep(.005)
    assert not window.jobs
    qt.processEvents()


@pytest.fixture
def workspace(qt,tmp_path):
    folder=tmp_path/'Monthly invoices'/'2026-11'
    shutil.copytree(Path(__file__).parents[1]/'examples'/'Monthly invoices'/'2026-11',folder)
    store=Store(tmp_path/'data')
    Service(store).seed_demo()
    window=MainWindow(store)
    window.change_page('Invoices')
    window.resize(1100,760)
    window.show()
    qt.processEvents()
    yield window,folder
    wait(qt,window)
    window.close()


def scan(qt,window,folder):
    window.invoice_root.setText(str(folder))
    window.scan_invoices()
    wait(qt,window)


def test_issue_opens_clean_invoice_draft_and_review_keeps_pdfs_per_account(qt,workspace,monkeypatch):
    window,folder=workspace
    monkeypatch.setattr(ui.QFileDialog,'getExistingDirectory',lambda *args:str(folder))
    monkeypatch.setattr(mail,'_open_smtp',lambda *args,**kwargs:pytest.fail('Draft/review must not use SMTP'))
    QTest.mouseClick(window.invoice_choose,Qt.MouseButton.LeftButton)
    wait(qt,window)
    assert window.invoice_month.currentData()=='2026-11'
    assert window.invoice_table.rowCount()==5 and len(window.selected_invoice_entries())==4
    assert '1 need an account' in window.invoice_summary.text()
    assert window.invoice_issue.isEnabled()
    parts=window.composers[True]
    parts['root'].setText('Old unrelated folder')
    parts['rows']=[dict(CustomerID='DEMO-003',InvoiceNumber='OLD',PDFPath='wrong.pdf')]
    old=QListWidgetItem('Old shared PDF')
    old.setData(Qt.ItemDataRole.UserRole,str(folder/'wrong.pdf'))
    parts['files'].addItem(old)
    parts['search'].setText('Old audience filter')
    assert 'dummy' not in parts
    window.invoice_template.setCurrentIndex(window.invoice_template.findData('demo-invoices'))
    reviews=[]
    class InspectReview:
        def __init__(self,parent,batch):
            reviews.append(batch)
        def exec(self):
            return 0
    monkeypatch.setattr(ui,'ReviewDialog',InspectReview)
    QTest.mouseClick(window.invoice_issue,Qt.MouseButton.LeftButton)
    assert window.title.text()=='Invoice batch'
    assert len(parts['rows'])==4 and parts['invoice_files'].count()==4
    assert parts['files'].count()==0 and parts['search'].text()=='' and 'dummy' not in parts
    assert parts['root'].text()==str(folder.resolve()) and parts['root'].isReadOnly()
    assert not parts['choose_root'].isEnabled()
    assert parts['template'].currentData()=='demo-invoices'
    assert '{invoice_numbers}' in parts['subject'].text()
    assert window.svc.list_batches()==[]  # Issue creates a draft only.
    window.prepare(parts)
    assert len(reviews)==1 and len(reviews[0]['messages'])==3
    assert reviews[0]['config']['mode']=='live' and window.svc.settings()['mode']=='mock'
    for message in reviews[0]['messages']:
        expected=[row for row in parts['rows'] if row['CustomerID']==message['customer_id']]
        assert message['state']=='review'
        assert len(message['attachments'])==len(expected)
        assert 'OLD' not in message['invoice_numbers']
        assert [window.svc.attachment_path(message['id'],i).read_bytes() for i in range(len(expected))]==[(folder/row['PDFPath']).read_bytes() for row in expected]
    with window.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0]==0


def test_assignment_keeps_exclusions_and_is_remembered_for_unchanged_file(qt,workspace,tmp_path):
    window,folder=workspace
    scan(qt,window,folder)
    excluded=next(entry for entry in window.visible_invoices if entry['invoice_number']=='DEMO-1001')
    index=window.visible_invoices.index(excluded)
    window.invoice_table.item(index,0).setCheckState(Qt.CheckState.Unchecked)
    unmatched=next(entry for entry in window.visible_invoices if not entry['customer_id'])
    window.invoice_table.selectRow(window.visible_invoices.index(unmatched))
    errors=[]
    def assign():
        dialog=qt.activeModalWidget()
        try:
            assert isinstance(dialog,ui.InvoiceAccountDialog)
            assert not dialog.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()
            dialog.search.setText('Orchard')
            for i in range(dialog.accounts.count()):
                if dialog.accounts.item(i).data(Qt.ItemDataRole.UserRole)=='DEMO-002':
                    dialog.accounts.setCurrentRow(i)
            QTest.mouseClick(dialog.buttons.button(QDialogButtonBox.StandardButton.Save),Qt.MouseButton.LeftButton)
        except BaseException as error:
            errors.append(error)
            if dialog:
                dialog.reject()
    QTimer.singleShot(0,assign)
    window.assign_invoice_account()
    if errors:
        raise errors[0]
    wait(qt,window)
    assigned=next(entry for entry in window.visible_invoices if entry['relative_path']==unmatched['relative_path'])
    assert assigned['customer_id']=='DEMO-002' and assigned['match']=='manual'
    selected={entry['relative_path'] for entry in window.selected_invoice_entries()}
    assert assigned['relative_path'] in selected and excluded['relative_path'] not in selected
    assert len(selected)==4
    window.invoice_template.setCurrentIndex(window.invoice_template.findData('demo-invoices'))
    reopened=MainWindow(Store(window.store.root))
    try:
        assert reopened.invoice_entries==[]  # Remembering a folder does not scan it automatically.
        assert reopened.invoice_root.text()==str(folder.resolve())
        assert reopened.invoice_template.currentData()=='demo-invoices'
        scan(qt,reopened,folder)
        restored=next(entry for entry in reopened.invoice_entries if entry['relative_path']==unmatched['relative_path'])
        assert restored['customer_id']=='DEMO-002' and restored['match']=='manual'
        replacement=PdfWriter()
        replacement.add_blank_page(width=200,height=200)
        replacement.add_metadata({'/Title':'Changed invoice bytes'})
        replacement.write(folder/unmatched['relative_path'])
        scan(qt,reopened,folder)
        changed=next(entry for entry in reopened.invoice_entries if entry['relative_path']==unmatched['relative_path'])
        assert changed['customer_id']=='' and changed['match']=='changed'
        assert changed not in reopened.selected_invoice_entries()
        assert reopened.svc.list_batches()==[]
    finally:
        reopened.close()


def test_month_filter_keeps_unparsed_files_visible_and_duplicate_pdf_contents_block_issue(qt,workspace):
    window,folder=workspace
    writer=PdfWriter()
    writer.add_blank_page(width=200,height=200)
    writer.add_metadata({'/Title':'Fictional December invoice'})
    writer.write(folder/'Harbour Arts (fictional)_2026-12-31_DEC-1.pdf')
    writer.add_metadata({'/Title':'Fictional unparsed invoice'})
    writer.write(folder/'Invoice needs details.pdf')
    original=folder/'Harbour Arts (fictional)_2026-11-30_DEMO-1001.pdf'
    duplicate=folder/'Harbour Arts (fictional)_2026-11-30_COPY-1.pdf'
    shutil.copyfile(original,duplicate)
    scan(qt,window,folder)
    assert window.invoice_month.currentData()=='2026-12' and len(window.visible_invoices)==1
    window.invoice_month.setCurrentIndex(window.invoice_month.findData('undated'))
    assert len(window.visible_invoices)==1 and not window.invoice_issue.isEnabled()
    window.invoice_month.setCurrentIndex(window.invoice_month.findData('2026-11'))
    assert len(window.visible_invoices)==6
    assert not window.invoice_issue.isEnabled() and 'same PDF contents' in window.invoice_summary.text()
    index=next(i for i,entry in enumerate(window.visible_invoices) if entry['relative_path']==duplicate.name)
    window.invoice_table.item(index,0).setCheckState(Qt.CheckState.Unchecked)
    assert window.invoice_issue.isEnabled()
    window.issue_invoices()
    assert all(entry['month']=='2026-11' for entry in window.composers[True]['folder_entries'])
    assert window.composers[True]['template'].currentData()=='__standard_invoice__'
    assert window.svc.list_batches()==[]


@pytest.mark.parametrize('return_to_invoices',[False,True])
def test_new_real_queue_is_detected_before_reissuing_old_selection(qt,workspace,return_to_invoices):
    window,folder=workspace
    scan(qt,window,folder)
    entry=window.selected_invoice_entries()[0]
    window.select_invoices(False)
    window.invoice_table.item(window.visible_invoices.index(entry),0).setCheckState(Qt.CheckState.Checked)
    customer=next(c for c in window.customer_records if c['id']==entry['customer_id'])
    window.svc.save_settings({'mode':'live_test','sent_folder':'Sent','allowlist':customer['to']+customer['cc']})
    batch=window.svc.prepare_invoice_folder_batch(folder,[entry],'Fictional','Test',True,month='2026-11')
    window.svc.approve_batch(batch['id'],batch['review_digest'])
    if return_to_invoices:
        window.change_page('New email batch')
        window.change_page('Invoices')
    else:
        with pytest.raises(ValueError,match='already been sent or queued'):
            window.issue_invoices()
    assert not window.selected_invoice_entries() and entry['previous_batches']
    assert not window.invoice_issue.isEnabled()
    window.invoice_table.item(window.visible_invoices.index(entry),0).setCheckState(Qt.CheckState.Checked)
    assert 'Previously sent/queued' in window.invoice_summary.text()
    window.issue_invoices()  # A deliberate re-selection may open a draft, with review still required.
    assert len(window.svc.list_batches())==1


def test_canceled_folder_choice_preserves_work_and_failed_scan_clears_stale_rows(qt,workspace,tmp_path,monkeypatch):
    window,folder=workspace
    scan(qt,window,folder)
    previous=window.selected_invoice_entries()
    monkeypatch.setattr(ui.QFileDialog,'getExistingDirectory',lambda *args:'')
    window.choose_invoice_folder()
    assert window.selected_invoice_entries()==previous and window.invoice_root.text()==str(folder.resolve())
    scan(qt,window,tmp_path/'Missing folder')
    assert window.invoice_table.rowCount()==0 and not window.invoice_issue.isEnabled()
    assert 'Cannot read invoice folder' in window.invoice_summary.text()
    assert window.invoice_choose.isEnabled() and window.invoice_scan.isEnabled()
    assert window.svc.list_batches()==[]
