import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
import threading
import time
from PySide6.QtCore import QPoint,QTimer,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QAbstractSpinBox,QDialogButtonBox,QMessageBox
import pytest
from ceb_emailer import ui
from ceb_emailer.storage import Store
from ceb_emailer.service import Service
from ceb_emailer.ui import MainWindow,ReviewDialog,ImportDialog


@pytest.fixture(scope='module')
def qt():
    app=QApplication.instance() or QApplication([])
    yield app


def test_all_sections_and_snapshot_review(qt,tmp_path):
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.seed_demo()
    window=MainWindow(store)
    window.show()
    qt.processEvents()
    assert window.stack.count()==8
    assert window.customer_table.rowCount()==3
    assert 'Sender:' in window.mode_banner.text() and 'review' in window.mode_banner.text().lower()
    for i in range(len(window.names)):
        window.change_page(i)
        qt.processEvents()
        assert window.title.text()==window.names[i]
    batch=svc.prepare_batch(['DEMO-001'],'Hello {customer_name}','Test body',shared_paths=[Path(__file__).parents[1]/'examples'/'Invoices'/'DEMO-1001.pdf'])
    review=ReviewDialog(window,batch)
    review.show()
    qt.processEvents()
    assert review.grid.rowCount()==1
    assert review.grid.columnCount()==10
    assert 'accounts@example.com' in review.text.toPlainText()
    assert review.files.count()==1
    assert review.batch['review_digest']==batch['review_digest']
    review.close()
    window.close()


def test_import_shared_recipient_warning_does_not_block(qt,tmp_path):
    window=MainWindow(Store(tmp_path))
    dialog=ImportDialog(Path(__file__).parents[1]/'examples'/'contacts.xlsx','contacts',[],window)
    dialog.preview()
    assert len(dialog.records)==3
    assert 'Warning:' in dialog.issues.toPlainText()
    assert dialog.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()
    dialog.close()
    window.close()


def test_background_result_returns_on_gui_thread(qt,tmp_path):
    import time
    from PySide6.QtCore import QThread
    window=MainWindow(Store(tmp_path))
    results=[]
    window.start_task(lambda:'mock result',lambda result:results.append((result,QThread.currentThread()==qt.thread())))
    deadline=time.monotonic()+3
    while window.jobs and time.monotonic()<deadline:
        qt.processEvents()
        time.sleep(0.005)
    assert results==[('mock result',True)]
    assert window.jobs==[]
    window.close()


def test_settings_supports_own_mailbox_and_resets_alias_consent(qt,tmp_path):
    store=Store(tmp_path)
    window=MainWindow(store)
    window.change_page('Settings')
    window.show()
    qt.processEvents()
    window.settings_widgets['username'].setText('owner@example.net')
    window.settings_widgets['from_address'].setText('owner@example.net')
    own=window.svc.save_settings(window.collect_settings())
    assert own['authorised_from']==['owner@example.net']
    assert not window.sender_permission.isVisible()
    window.settings_widgets['from_address'].setText('alias@example.net')
    qt.processEvents()
    assert window.sender_permission.isVisible()
    assert not window.sender_permission.isChecked()
    window.sender_permission.setChecked(True)
    cfg=window.svc.save_settings(window.collect_settings(),confirm_sender=True)
    assert 'alias@example.net' in cfg['authorised_from']
    window.load_settings()
    assert window.sender_permission.isChecked()
    window.settings_widgets['sent_folder'].setCurrentText('Old mailbox Sent')
    window.settings_widgets['username'].setText('different@example.net')
    assert not window.sender_permission.isChecked()
    assert not window.settings_widgets['sent_folder'].currentText()
    window.close()


def wait_for(qt,condition):
    deadline=time.monotonic()+3
    while not condition() and time.monotonic()<deadline:
        qt.processEvents()
        time.sleep(0.005)
    assert condition()


def account_test_window(qt,tmp_path,monkeypatch):
    window=MainWindow(Store(tmp_path))
    window.change_page('Settings')
    window.settings_widgets['username'].setText('owner@example.net')
    window.settings_widgets['from_address'].setText('owner@example.net')
    window.show()
    window.settings_scroll.ensureWidgetVisible(window.test_connection_button)
    qt.processEvents()
    messages=[]
    for method in ('information','warning'):
        monkeypatch.setattr(ui.QMessageBox,method,lambda parent,title,body,kind=method:messages.append((kind,title,body)))
    # A connection check must never persist credentials or submit mail.
    monkeypatch.setattr(ui,'save_password',lambda *args:pytest.fail('Testing must not save passwords'))
    return window,messages


@pytest.mark.parametrize('change_account',[False,True])
def test_connection_button_checks_real_login_without_changing_saved_mode(qt,tmp_path,monkeypatch,change_account):
    window,messages=account_test_window(qt,tmp_path,monkeypatch)
    started,release=threading.Event(),threading.Event()
    calls=[]
    def check(cfg,*,progress,password):
        calls.append((cfg,password))
        progress('Checking SMTP login now')
        started.set()
        if not release.wait(3):
            raise RuntimeError('Test release timed out')
        return {'ok':True,'smtp':True,'imap':True,'folders':['Sent Items'],'detail':'Both authenticated.'}
    monkeypatch.setattr(ui,'test_connections',check)
    window.password.setText('fictional-entered-secret')
    try:
        QTest.mouseClick(window.test_connection_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:started.is_set() and 'Checking SMTP' in window.connection_result.toPlainText())
        assert window.connection_test_running
        assert not window.test_connection_button.isEnabled()
        assert not window.save_settings_button.isEnabled()
        assert window.connection_progress.isVisible()
        window.test_account()  # Even another invocation cannot start a second thread.
        assert len(calls)==1
        assert calls[0][0]['mode']=='live_test'
        assert calls[0][1]=='fictional-entered-secret'
        assert 'mode' not in window.settings_widgets and 'allowlist' not in window.settings_widgets
        assert window.svc.settings()['mode']=='mock'
        window.connection_test_elapsed=14
        window.connection_test_tick()
        assert '15s' in window.test_connection_button.text()
        assert 'Still waiting' in window.connection_result.toPlainText()
        if change_account:
            window.settings_widgets['username'].setText('different@example.net')
            window.password.setText('fictional-new-password')
        release.set()
        wait_for(qt,lambda:not window.jobs)
        assert not window.connection_test_running
        assert window.test_connection_button.isEnabled() and window.save_settings_button.isEnabled()
        assert not window.connection_progress.isVisible()
        assert not window.connection_test_timer.isActive()
        assert messages[0][0:2]==('information','Connection test succeeded')
        assert 'No email was sent' in messages[0][2]
        assert window.svc.settings()['mode']=='mock'
        assert window.password.text()==('fictional-new-password' if change_account else 'fictional-entered-secret')
        folders=window.settings_widgets['sent_folder']
        if change_account:
            assert folders.count()==0
            assert 'Account fields changed' in window.connection_result.toPlainText()
        else:
            assert [folders.itemText(i) for i in range(folders.count())]==['Sent Items']
    finally:
        release.set()
        wait_for(qt,lambda:not window.jobs)
        window.close()


@pytest.mark.parametrize('worker_error',[False,True])
def test_connection_button_shows_failure_and_restores_controls(qt,tmp_path,monkeypatch,worker_error):
    window,messages=account_test_window(qt,tmp_path,monkeypatch)
    def check(cfg,*,progress,password):
        assert password is None
        progress('Checking the saved password')
        if worker_error:
            raise RuntimeError('The desktop wallet is locked')
        return {'ok':False,'smtp':False,'imap':False,'folders':[],'detail':'SMTP login rejected; check the password.'}
    monkeypatch.setattr(ui,'test_connections',check)
    try:
        QTest.mouseClick(window.test_connection_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        assert len(messages)==1 and messages[0][0]=='warning'
        assert ('wallet is locked' if worker_error else 'SMTP login rejected') in messages[0][2]
        assert 'No email was sent' in window.connection_result.toPlainText()
        assert window.connection_result.isReadOnly()
        assert not window.connection_test_running
        assert window.test_connection_button.isEnabled() and window.save_settings_button.isEnabled()
        assert not window.connection_progress.isVisible()
        assert not window.connection_test_timer.isActive()
        assert window.svc.settings()['mode']=='mock'
    finally:
        wait_for(qt,lambda:not window.jobs)
        window.close()


@pytest.mark.parametrize('focused',[False,True])
@pytest.mark.parametrize('trackpad',[False,True])
def test_scrolling_over_number_fields_preserves_values(qt,tmp_path,focused,trackpad):
    window=MainWindow(Store(tmp_path))
    window.change_page('Settings')
    window.show()
    qt.processEvents()
    bar=window.settings_scroll.verticalScrollBar()
    try:
        for key in ('smtp_port','imap_port','rate_seconds','max_recipients','max_attachment_mb','overdue_minutes'):
            field=window.settings_widgets[key]
            assert field.buttonSymbols()==QAbstractSpinBox.ButtonSymbols.NoButtons
            original=field.value()
            for direction in (-1,1):
                window.settings_scroll.ensureWidgetVisible(field)
                qt.processEvents()
                bar.setValue(min(bar.maximum()-60,max(60,bar.value())))
                (field if focused else window.save_settings_button).setFocus()
                qt.processEvents()
                before=bar.value()
                point=field.mapTo(window,field.rect().center())
                QTest.wheelEvent(window.windowHandle(),point,QPoint() if trackpad else QPoint(0,120*direction),pixelDelta=QPoint(0,30*direction) if trackpad else QPoint())
                qt.processEvents()
                assert field.value()==original,key
                if not trackpad:
                    assert (bar.value()-before)*direction<0,(key,before,bar.value())
        field=window.settings_widgets['smtp_port']
        field.setFocus()
        field.selectAll()
        QTest.keyClicks(field,'2525')
        QTest.keyClick(field,Qt.Key.Key_Tab)
        assert field.value()==2525
        field=window.settings_widgets['max_attachment_mb']
        field.setFocus()
        field.selectAll()
        QTest.keyClicks(field,'12.5')
        QTest.keyClick(field,Qt.Key.Key_Tab)
        assert field.value()==12.5
        assert window.svc.settings()['smtp_port']==465  # Editing alone never saves settings.
    finally:
        window.close()


@pytest.mark.parametrize('focused',[False,True])
@pytest.mark.parametrize('trackpad',[False,True])
def test_scrolling_over_import_dropdowns_keeps_mapping_and_preview(qt,tmp_path,focused,trackpad):
    window=MainWindow(Store(tmp_path))
    dialog=ImportDialog(Path(__file__).parents[1]/'examples'/'contacts.xlsx','contacts',[],window)
    dialog.show()
    dialog.preview()
    qt.processEvents()
    original_records=dialog.records
    save=dialog.buttons.button(QDialogButtonBox.StandardButton.Save)
    bar=dialog.mapping_scroll.verticalScrollBar()
    try:
        assert save.isEnabled()
        for field in dialog.mapping.values():
            assert isinstance(field,ui.ManualComboBox)
            original=field.currentData()
            for direction in (-1,1):
                dialog.mapping_scroll.ensureWidgetVisible(field)
                qt.processEvents()
                bar.setValue(min(bar.maximum()-1,max(1,bar.value())))
                (field if focused else save).setFocus()
                qt.processEvents()
                before=bar.value()
                point=field.mapTo(dialog,field.rect().center())
                QTest.wheelEvent(dialog.windowHandle(),point,QPoint() if trackpad else QPoint(0,120*direction),pixelDelta=QPoint(0,30*direction) if trackpad else QPoint())
                qt.processEvents()
                assert field.currentData()==original
                assert field.hasFocus()==focused
                assert dialog.records is original_records and save.isEnabled()
                if not trackpad:
                    assert (bar.value()-before)*direction<0
    finally:
        dialog.reject()
        window.close()


def test_dropdown_click_and_keyboard_choices_still_work_and_require_new_preview(qt,tmp_path):
    from PySide6.QtWidgets import QComboBox
    store=Store(tmp_path)
    window=MainWindow(store)
    dialog=ImportDialog(Path(__file__).parents[1]/'examples'/'contacts.xlsx','contacts',['DEMO-001'],window)
    dialog.show()
    dialog.preview()
    save=dialog.buttons.button(QDialogButtonBox.StandardButton.Save)
    try:
        assert all(isinstance(combo,ui.ManualComboBox) for combo in window.findChildren(QComboBox))
        assert not save.isEnabled() and 'replacement confirmation' in dialog.import_status.text()
        dialog.replace.setChecked(True)
        assert save.isEnabled()
        field=dialog.mapping['Address2']
        dialog.mapping_scroll.ensureWidgetVisible(field)
        qt.processEvents()
        QTest.mouseClick(field,Qt.MouseButton.LeftButton)
        qt.processEvents()
        index=field.model().index(field.findData('Contact'),0)
        field.view().scrollTo(index)
        qt.processEvents()
        QTest.qWait(200)  # Qt briefly suppresses popup releases after the opening click.
        QTest.mouseMove(field.view().viewport(),field.view().visualRect(index).center())
        QTest.mouseClick(field.view().viewport(),Qt.MouseButton.LeftButton,pos=field.view().visualRect(index).center())
        assert field.currentData()=='Contact'
        assert not dialog.records and not save.isEnabled() and not dialog.replace.isChecked()
        assert 'Preview mapped records' in dialog.import_status.text()
        before=field.currentIndex()
        QTest.keyClick(field,Qt.Key.Key_Down)
        assert field.currentIndex()==before+1
        assert store.list_customers()==[]
    finally:
        dialog.reject()
        window.close()


def test_import_explains_blocking_rows_and_updates_after_corrections(qt,tmp_path):
    from openpyxl import Workbook
    workbook=Workbook()
    workbook.active.append(['A/C','Name','Email','Second Email'])
    workbook.active.append(['001','','one@example.com',''])
    workbook.active.append(['002','Venue Two','two@example.com','reference@example.net>'])
    workbook.active.append(['003','Venue Three','three@example.com','reference@example.net>'])
    path=tmp_path/'Needs corrections.xlsx'
    workbook.save(path)
    window=MainWindow(Store(tmp_path/'data'))
    dialog=ImportDialog(path,'contacts',[],window)
    save=dialog.buttons.button(QDialogButtonBox.StandardButton.Save)
    try:
        assert 'Preview' in dialog.import_status.text() and not save.isEnabled()
        dialog.preview()
        assert 'Save blocked: 3 errors' in dialog.import_status.text()
        assert 'Review / correct source rows' in dialog.import_status.text()
        assert dialog.import_status.property('state')=='error' and not save.isEnabled()
        dialog.rows[0]['Name']='Venue One'
        for row in dialog.rows[1:]:
            row['Second Email']='reference@example.net'
        dialog.preview()
        assert dialog.import_status.property('state')=='ready'
        assert 'Ready to save 3 records' in dialog.import_status.text() and save.isEnabled()
        assert window.svc.customers()==[]
    finally:
        dialog.reject()
        window.close()


@pytest.mark.parametrize('kind',['customer','template'])
def test_delete_requires_explicit_confirmation_and_refreshes_selectors(qt,tmp_path,kind):
    store=Store(tmp_path)
    Service(store).seed_demo()
    window=MainWindow(store)
    window.show()
    errors=[]
    try:
        if kind=='customer':
            window.change_page('Customers')
            action=window.delete_customer_button
            assert not action.isEnabled()
            target=window.customer_records[0]
            window.customer_table.selectRow(0)
            window.customer_fields['name'].setText('Unsaved edit')
            records=window.svc.customers
        else:
            window.change_page('Templates')
            action=window.delete_template_button
            assert not action.isEnabled()
            target=window.template_records[0]
            window.template_list.setCurrentRow(0)
            window.template_name.setText('Unsaved edit')
            records=window.svc.templates
            for parts in window.composers.values():
                parts['template'].setCurrentIndex(parts['template'].findData(target['id']))
        qt.processEvents()
        assert action.isEnabled()
        original_count=len(records())
        for response in ('default','escape','delete'):
            def answer(response=response):
                dialog=qt.activeModalWidget()
                try:
                    assert isinstance(dialog,QMessageBox)
                    assert 'Are you sure' in dialog.text() and target['name'] in dialog.text()
                    assert 'Unsaved edit' not in dialog.text()
                    cancel=dialog.button(QMessageBox.StandardButton.Cancel)
                    assert dialog.defaultButton()==cancel and dialog.escapeButton()==cancel
                    if response=='default':
                        QTest.keyClick(dialog,Qt.Key.Key_Return)
                    elif response=='escape':
                        QTest.keyClick(dialog,Qt.Key.Key_Escape)
                    else:
                        delete=next(b for b in dialog.buttons() if dialog.buttonRole(b)==QMessageBox.ButtonRole.DestructiveRole)
                        QTest.mouseClick(delete,Qt.MouseButton.LeftButton)
                except BaseException as error:
                    errors.append(error)
                    if dialog:
                        dialog.reject()
            QTimer.singleShot(0,answer)
            QTest.mouseClick(action,Qt.MouseButton.LeftButton)
            qt.processEvents()
            if errors:
                raise errors[0]
            assert len(records())==original_count-(response=='delete')
        assert not action.isEnabled()
        if kind=='customer':
            assert window.editing_customer is None
            assert window.customer_fields['id'].text()==''
            for parts in window.composers.values():
                assert target['id'] not in [parts['audience'].item(i).data(Qt.ItemDataRole.UserRole) for i in range(parts['audience'].count())]
        else:
            assert window.editing_template is None
            assert window.template_name.text()==''
            for parts in window.composers.values():
                assert parts['template'].findData(target['id'])==-1
                assert parts['subject'].text()==target['subject']
                assert parts['body'].toPlainText()==target['body']
    finally:
        window.close()


@pytest.mark.parametrize('invoice',[False,True])
@pytest.mark.parametrize('size',[(1100,760),(1420,930)])
def test_attachment_controls_keep_their_height_in_resized_windows(qt,tmp_path,invoice,size):
    window=MainWindow(Store(tmp_path))
    window.resize(*size)
    window.change_page('Invoice batch' if invoice else 'New email batch')
    window.show()
    qt.processEvents()
    parts=window.composers[invoice]
    try:
        assert parts['body'].height()>=160
        assert parts['files'].height()>=130
        assert parts['scroll'].horizontalScrollBar().maximum()==0
        if invoice:
            assert parts['root'].height()>=parts['root'].sizeHint().height()
        assert 'dummy' not in parts
        for key in ('prepare',):
            widget=parts[key]
            assert window.rect().contains(widget.mapTo(window,widget.rect().topLeft()))
            assert window.rect().contains(widget.mapTo(window,widget.rect().bottomRight()))
        scroll=parts['scroll']
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        qt.processEvents()
        for key in ('files','add_file','open_file','remove_file'):
            widget=parts[key]
            assert scroll.viewport().rect().contains(widget.mapTo(scroll.viewport(),widget.rect().topLeft()))
            assert scroll.viewport().rect().contains(widget.mapTo(scroll.viewport(),widget.rect().bottomRight()))
    finally:
        window.close()


def test_invoice_attachments_can_be_added_opened_and_removed(qt,tmp_path,monkeypatch):
    folder=tmp_path/'Invoice files with spaces'
    folder.mkdir()
    paths=[folder/'Invoice 001 résumé.pdf',folder/'Invoice 002.pdf']
    for path in paths:
        path.write_bytes(b'Fictional attachment test')
    window=MainWindow(Store(tmp_path/'data'))
    window.change_page('Invoice batch')
    window.show()
    qt.processEvents()
    parts=window.composers[True]
    parts['scroll'].verticalScrollBar().setValue(parts['scroll'].verticalScrollBar().maximum())
    urls=[]
    monkeypatch.setattr(ui.QFileDialog,'getOpenFileNames',lambda *args:([str(paths[0]),str(folder)+'/./'+paths[0].name,str(paths[1])],''))
    monkeypatch.setattr(ui.QDesktopServices,'openUrl',lambda url:urls.append(url.toLocalFile()) or True)
    try:
        assert not parts['open_file'].isEnabled() and not parts['remove_file'].isEnabled()
        QTest.mouseClick(parts['add_file'],Qt.MouseButton.LeftButton)
        qt.processEvents()
        assert parts['files'].count()==2
        assert parts['attachment_count'].text()=='2 shared attachments'
        assert parts['files'].item(0).toolTip()==str(paths[0])
        assert parts['open_file'].isEnabled() and parts['remove_file'].isEnabled()
        parts['files'].setCurrentRow(1)
        QTest.mouseClick(parts['open_file'],Qt.MouseButton.LeftButton)
        assert [Path(url) for url in urls]==[paths[1].resolve()]
        QTest.mouseClick(parts['add_file'],Qt.MouseButton.LeftButton)
        assert parts['files'].count()==2  # Repeated selections never add duplicate paths.
        QTest.mouseClick(parts['remove_file'],Qt.MouseButton.LeftButton)
        assert parts['files'].count()==1
        QTest.mouseClick(parts['remove_file'],Qt.MouseButton.LeftButton)
        assert parts['files'].count()==0
        assert not parts['open_file'].isEnabled() and not parts['remove_file'].isEnabled()
        assert all(path.is_file() for path in paths)  # Removing an attachment leaves the source file intact.
        QTest.mouseClick(parts['add_file'],Qt.MouseButton.LeftButton)
        paths[0].unlink()
        with pytest.raises(ValueError,match='no longer available'):
            window.open_source_attachment(parts)
        assert len(urls)==1
    finally:
        window.close()


def test_customer_account_fields_save_reload_and_search(qt,tmp_path):
    store=Store(tmp_path/'data')
    Service(store).seed_demo()
    window=MainWindow(store)
    window.resize(1100,760)
    window.show()
    window.customer_table.selectRow(0)
    qt.processEvents()
    details={'address1':'12 Fictional Road','address2':'Demo Town','address3':'Co. Example','contact':'Sam Example','second_email':'reference@example.net'}
    try:
        assert 'dropbox_url' not in window.customer_fields and 'invoice_folder' not in window.customer_fields
        assert [window.customer_table.horizontalHeaderItem(i).text() for i in range(8)]==['A/C','Name','Address 1','Address 2','Address 3','Contact','Email','Second Email']
        for key,value in details.items():
            window.customer_fields[key].setText(value)
        window.save_customer()
        saved=store.get_customer('DEMO-001')
        assert saved['second_email']==['reference@example.net']
        assert all(saved[key]==details[key] for key in ('address1','address2','address3','contact'))
        window.new_customer()
        window.customer_table.selectRow(0)
        for key,value in details.items():
            assert window.customer_fields[key].text()==value
        for term in ('fictional road','sam example','reference@example.net'):
            window.customer_search.setText(term)
            assert window.customer_table.rowCount()==1
            assert window.visible_customers[0]['id']=='DEMO-001'
        assert window.customer_scroll.horizontalScrollBar().maximum()==0
        batch=window.svc.prepare_batch(['DEMO-001'],'Test','Fictional')
        assert 'reference@example.net' not in batch['messages'][0]['to']+batch['messages'][0]['cc']+batch['messages'][0]['bcc']
    finally:
        window.close()


def test_invoice_batch_uses_selected_local_folder(qt,tmp_path,monkeypatch):
    folder=Path(__file__).parents[1]/'examples'/'Invoices'
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.seed_demo()
    window=MainWindow(store)
    window.change_page('Invoice batch')
    parts=window.composers[True]
    assert 'customer_folders' not in parts
    parts['root'].setText(str(folder))
    parts['rows']=[{'CustomerID':'DEMO-001','InvoiceNumber':'1','PDFPath':'DEMO-1001.pdf'}]
    parts['subject'].setText('Invoices {invoice_numbers}')
    parts['body'].setPlainText('Hello {customer_name}')
    parts['audience'].item(0).setCheckState(Qt.CheckState.Checked)
    reviews=[]
    class InspectReview:
        def __init__(self,parent,batch):
            reviews.append(batch)
        def exec(self):
            return 0
    monkeypatch.setattr(ui,'ReviewDialog',InspectReview)
    try:
        window.prepare(parts)
        assert len(reviews)==1
        assert reviews[0]['messages'][0]['attachments'][0]['name']=='DEMO-1001.pdf'
        assert reviews[0]['messages'][0]['state']=='review'
    finally:
        window.close()


@pytest.mark.parametrize('save',[False,True])
@pytest.mark.parametrize('replace',[False,True])
def test_customer_listing_import_previews_without_saving_and_requires_replacement_consent(qt,tmp_path,monkeypatch,save,replace):
    from openpyxl import Workbook
    workbook=Workbook()
    sheet=workbook.active
    sheet.cell(2,5,'Fictional Company')
    sheet.cell(6,1,'Customer Listing')
    for column,header in {2:'A/C',3:'Name',6:'Phone',7:'Fax',8:'Address1',11:'Address2',12:'Address3',13:'Address4',14:'Contact',15:'Email',16:'2nd E Mail',17:'Type'}.items():
        sheet.cell(10,column,header)
    for column,value in {2:'00123',3:'Fictional Venue',6:'ignored phone',8:'12 Example Road',12:'Co. Example',13:'ignored address',14:'Sam Example',15:'venue@example.com',16:'reference@example.net',17:'Customer'}.items():
        sheet.cell(11,column,value)
    path=tmp_path/'CustomerListing.xlsx'
    workbook.save(path)
    store=Store(tmp_path/'data')
    if replace:
        Service(store).save_customer(dict(id='00123',name='Previous venue',to=['old@example.com'],cc=['books@example.com'],address2='Old address',active=False))
    before=store.list_customers()
    window=MainWindow(store)
    window.show()
    monkeypatch.setattr(ui.QFileDialog,'getOpenFileName',lambda *args:(str(path),''))
    warnings=[]
    monkeypatch.setattr(ui.QMessageBox,'warning',lambda *args:warnings.append(args[2]))
    errors=[]
    def inspect():
        dialog=qt.activeModalWidget()
        try:
            assert isinstance(dialog,ImportDialog)
            assert not dialog.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()
            assert dialog.mapping['CustomerID'].currentData()=='A/C'
            assert dialog.mapping['To'].currentData()=='Email'
            assert dialog.mapping['SecondEmail'].currentData()=='2nd E Mail'
            assert 'DropboxLink' not in dialog.mapping and 'InvoiceFolder' not in dialog.mapping
            dialog.preview()
            assert len(dialog.records)==1
            assert store.list_customers()==before  # Opening and previewing never imports records.
            assert dialog.preview_table.item(0,0).text()=='00123'
            assert dialog.preview_table.item(0,2).text()=='12 Example Road'
            assert dialog.preview_table.item(0,7).text()=='reference@example.net'
            if replace:
                assert dialog.preview_table.item(0,8).text()=='books@example.com'
                dialog.accept_checked()
                assert warnings and dialog.isVisible()
            if save:
                dialog.replace.setChecked(replace)
                QTest.mouseClick(dialog.buttons.button(QDialogButtonBox.StandardButton.Save),Qt.MouseButton.LeftButton)
            else:
                dialog.reject()
        except BaseException as error:
            errors.append(error)
            if dialog:
                dialog.reject()
    QTimer.singleShot(0,inspect)
    try:
        window.import_customers()
        if errors:
            raise errors[0]
        if save:
            saved=store.get_customer('00123')
            assert saved['name']=='Fictional Venue' and saved['address1']=='12 Example Road'
            assert saved['address2']=='' and saved['address3']=='Co. Example' and saved['contact']=='Sam Example'
            assert saved['to']==['venue@example.com'] and saved['second_email']==['reference@example.net']
            assert saved['cc']==(['books@example.com'] if replace else [])
            assert saved['active']==(not replace)
            assert not any(key in saved for key in ('phone','fax','address4','dropbox_url','invoice_folder'))
            assert window.customer_table.rowCount()==1
            window.customer_table.selectRow(0)
            assert window.customer_fields['second_email'].text()=='reference@example.net'
        else:
            assert store.list_customers()==before
    finally:
        window.close()


@pytest.mark.parametrize('use_corrections',[False,True])
def test_import_source_corrections_are_in_memory_and_require_confirmation(qt,tmp_path,use_corrections):
    import hashlib
    from openpyxl import Workbook
    workbook=Workbook()
    workbook.active.append(['A/C','Name','Email','Second Email'])
    workbook.active.append(['001','', 'venue@example.com','reference@example.net>'])
    path=tmp_path/'Needs correction.xlsx'
    workbook.save(path)
    original=hashlib.sha256(path.read_bytes()).digest()
    store=Store(tmp_path/'data')
    window=MainWindow(store)
    importer=ImportDialog(path,'contacts',[],window)
    importer.show()
    importer.preview()
    assert not importer.records and not importer.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()
    errors=[]
    def correct():
        dialog=qt.activeModalWidget()
        try:
            assert isinstance(dialog,ui.SourceRowsDialog)
            assert dialog.grid.item(0,0).text()=='2'
            assert not dialog.grid.item(0,0).flags()&Qt.ItemFlag.ItemIsEditable
            dialog.grid.item(0,2).setText('Fictional Venue')
            secondary=dialog.grid.item(0,4)
            dialog.grid.setCurrentItem(secondary)
            dialog.grid.editItem(secondary)
            qt.processEvents()
            editor=qt.focusWidget()
            QTest.keyClick(editor,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
            QTest.keyClicks(editor,'reference@example.net')
            if use_corrections:
                QTest.mouseClick(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save),Qt.MouseButton.LeftButton)
            else:
                QTest.mouseClick(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel),Qt.MouseButton.LeftButton)
        except BaseException as error:
            errors.append(error)
            if dialog:
                dialog.reject()
    QTimer.singleShot(0,correct)
    try:
        importer.correct_source()
        if errors:
            raise errors[0]
        assert bool(importer.records)==use_corrections
        assert importer.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()==use_corrections
        assert importer.rows[0]['Name']==('Fictional Venue' if use_corrections else '')
        assert importer.rows[0]['Second Email']==('reference@example.net' if use_corrections else 'reference@example.net>')
        if use_corrections:
            assert importer.records[0]['second_email']==['reference@example.net']
        assert hashlib.sha256(path.read_bytes()).digest()==original
        assert store.list_customers()==[]
    finally:
        importer.reject()
        window.close()


def test_import_preview_checks_preserved_recipients_before_saving(qt,tmp_path):
    from openpyxl import Workbook
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.save_customer(dict(id='001',name='Previous',to=['old@example.com'],cc=['new@example.com']))
    before=svc.customers()
    workbook=Workbook()
    workbook.active.append(['A/C','Name','Email'])
    workbook.active.append(['001','New Name','new@example.com'])
    path=tmp_path/'Retained Cc.xlsx'
    workbook.save(path)
    window=MainWindow(store)
    importer=ImportDialog(path,'contacts',['001'],window)
    try:
        importer.preview()
        assert not importer.records
        assert 'appears more than once' in importer.issues.toPlainText()
        assert not importer.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled()
        assert svc.customers()==before
    finally:
        importer.reject()
        window.close()


def test_history_sent_copy_repair_confirms_original_mailbox_and_runs_filing_only(qt,tmp_path,monkeypatch):
    import json
    store=Store(tmp_path/'data')
    svc=Service(store)
    svc.seed_demo()
    customer=svc.customers()[0]
    svc.save_settings({'mode':'live_test','sent_folder':'Original Sent','sent_policy':'provider','allowlist':customer['to']+customer['cc']})
    batch=svc.prepare_batch(['DEMO-001'],'Delivered dummy','Fictional test',dummy=True)
    svc.approve_batch(batch['id'],batch['review_digest'])
    mid=batch['messages'][0]['id']
    with store.connect() as db:
        db.execute("UPDATE messages SET state='accepted',sent_state='pending',result=? WHERE id=?",(json.dumps({'submission_state':'accepted'}),mid))
    svc.save_settings({'username':'other@example.net','from_address':'other@example.net','sent_folder':'Other Sent'})
    window=MainWindow(store)
    window.change_page('Sending history')
    window.show()
    window.history_table.selectRow(0)
    qt.processEvents()
    confirmations=[]
    repairs=[]
    notices=[]
    approved=[False]
    def confirm(parent,title,text):
        confirmations.append(text)
        return approved[0]
    def repair(selected_store,ids):
        repairs.append(ids)
        return dict(filed=1,already_filed=0,filing_pending=0,filing_uncertain=0,locked=False)
    monkeypatch.setattr(ui,'confirm',confirm)
    monkeypatch.setattr(ui,'repair_sent_copies',repair)
    monkeypatch.setattr(ui.QMessageBox,'information',lambda parent,title,text:notices.append(text))
    try:
        assert window.sent_repair_button.isEnabled()
        QTest.mouseClick(window.sent_repair_button,Qt.MouseButton.LeftButton)
        assert not repairs and not window.jobs
        approved[0]=True
        QTest.mouseClick(window.sent_repair_button,Qt.MouseButton.LeftButton)
        wait_for(qt,lambda:not window.jobs)
        assert repairs==[[mid]]
        assert batch['config']['username'] in confirmations[-1] and 'Original Sent' in confirmations[-1]
        assert 'Other Sent' not in confirmations[-1]
        assert 'No emails were sent again' in notices[-1]
        assert not window.sent_repair_running
    finally:
        wait_for(qt,lambda:not window.jobs)
        window.close()
