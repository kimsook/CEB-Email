"""CEB native desktop workflow. All mail operations run outside the GUI thread."""
from __future__ import annotations

import json
import re
import sys
import uuid
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt, QThread, Signal, Slot, QUrl, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLayout, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox, QSplitter,
    QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
from .delivery import repair_sent_copies, run_once
from .imports import map_contacts, map_invoices, read_table, suggest_contact_mapping
from .invoices import invoice_folder, invoice_path, scan_invoice_folder
from .mail import save_password, test_connections
from .service import Service, addresses, valid_address
from .theme import STYLE


def note(text):
    widget=QLabel(text)
    widget.setObjectName('muted')
    widget.setWordWrap(True)
    return widget


def button(text, callback, primary=False, *, danger=False):
    widget=QPushButton(text)
    if danger:
        widget.setObjectName('danger')
    elif primary:
        widget.setObjectName('primary')
    widget.clicked.connect(lambda _checked=False: callback())
    return widget


def table(headers):
    widget=QTableWidget(0,len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.setAlternatingRowColors(True)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.verticalHeader().hide()
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    widget.horizontalHeader().setStretchLastSection(True)
    return widget


def fill(widget,rows):
    blocked=widget.blockSignals(True)
    try:
        widget.setRowCount(len(rows))
        for r,values in enumerate(rows):
            for c,value in enumerate(values):
                item=QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                widget.setItem(r,c,item)
    finally:
        widget.blockSignals(blocked)


def joined(values):
    return '; '.join(values or [])


def confirm(parent,title,text):
    return QMessageBox.question(parent,title,text,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes


def confirm_delete(parent,kind,name,detail):
    dialog=QMessageBox(parent)
    dialog.setWindowTitle('Delete '+kind)
    dialog.setIcon(QMessageBox.Icon.Question)
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.setText(f'Are you sure you want to delete {kind} “{name}”?')
    dialog.setInformativeText(detail)
    delete=QPushButton('Delete')
    delete.setObjectName('danger')
    dialog.addButton(delete,QMessageBox.ButtonRole.DestructiveRole)
    cancel=dialog.addButton(QMessageBox.StandardButton.Cancel)
    dialog.setDefaultButton(cancel)
    dialog.setEscapeButton(cancel)
    dialog.exec()
    return dialog.clickedButton()==delete


def confirm_cancel(parent,batch):
    pending=sum(m['state'] in ('review','queued','overdue') for m in batch['messages'])
    dialog=QMessageBox(parent)
    dialog.setWindowTitle('Cancel remaining emails')
    dialog.setIcon(QMessageBox.Icon.Question)
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    label='email' if pending==1 else 'emails'
    dialog.setText(f'Are you sure you want to cancel the {pending} waiting {label} in this batch?')
    dialog.setInformativeText(f"Batch: {batch['id']}\nSender: {batch['config']['from_address']}\n\nThis affects every waiting email in this batch, including emails outside these filters or on other pages. Other batches continue.\n\nAn email already sending may finish. Emails already sent cannot be recalled.")
    stop=QPushButton('Cancel remaining emails')
    stop.setObjectName('danger')
    dialog.addButton(stop,QMessageBox.ButtonRole.DestructiveRole)
    keep=dialog.addButton('Keep emails',QMessageBox.ButtonRole.RejectRole)
    dialog.setDefaultButton(keep)
    dialog.setEscapeButton(keep)
    dialog.exec()
    return dialog.clickedButton()==stop


class ManualNumberField:
    """Keep page scrolling from stepping a numeric setting, even while focused."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self,event):
        event.ignore()


class IntegerField(ManualNumberField,QSpinBox):
    pass


class DecimalField(ManualNumberField,QDoubleSpinBox):
    pass


class ManualComboBox(QComboBox):
    """Leave wheel gestures to the page; change selections by click or keyboard."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self,event):
        event.ignore()


STATE_NAMES={'review':'Awaiting review','queued':'Queued','sending':'Sending','accepted':'Accepted by outgoing server','partial':'Some recipients rejected','failed':'Failed before submission','uncertain':'Outcome uncertain','overdue':'Overdue — review required','cancelled':'Cancelled'}
SENT_NAMES={'none':'No Sent copy yet','pending':'Sent copy pending','filing':'Saving Sent copy','filed':'Sent copy confirmed','uncertain':'Sent copy uncertain','skipped':'Mailbox copy not requested'}
BATCH_NAMES={'review':'Awaiting review','queued':'Queued','scheduled':'Scheduled','overdue':'Overdue — review required','finished':'Completed','attention':'Needs attention','cancelled':'Cancelled'}
CONTACT_COLUMNS=[('CustomerID','A/C (Account)'),('Name','Name'),('Address1','Address 1'),('Address2','Address 2'),('Address3','Address 3'),('Contact','Contact'),('To','Email'),('SecondEmail','Second Email'),('Cc','Cc (optional)'),('Bcc','Bcc (optional)'),('Group','Group (optional)'),('Active','Active (optional)')]
INVOICE_SUBJECT='Your invoices: {invoice_numbers}'
INVOICE_BODY='Hello {greeting_name},\n\nPlease find your invoices attached: {invoice_numbers}.\n\nIf you have any questions, please reply to this email.\n\nThank you.'


def message_state(message,mode):
    if mode=='mock' and message['state']=='accepted':
        return 'Mock accepted (simulation)'
    return STATE_NAMES.get(message['state'],message['state'])


class Task(QThread):
    completed=Signal(object)
    failed=Signal(str)
    progress=Signal(str)
    def __init__(self,fn,parent):
        super().__init__(parent)
        self.fn=fn
    def run(self):
        try:
            self.completed.emit(self.fn())
        except Exception as exc:
            self.failed.emit(str(exc))


class SourceRowsDialog(QDialog):
    def __init__(self,rows,headers,parent,first_row=None):
        super().__init__(parent)
        self.setWindowTitle('Review or correct this import')
        self.resize(1060,680)
        layout=QVBoxLayout(self)
        layout.addWidget(note('Double-click a cell to correct it. These changes apply only to this import; the original spreadsheet is not changed.'))
        self.grid=table(['Excel / CSV row']+headers)
        fill(self.grid,[[getattr(row,'source_row',i+2)]+[row.get(header,'') for header in headers] for i,row in enumerate(rows)])
        self.grid.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked|QAbstractItemView.EditTrigger.EditKeyPressed|QAbstractItemView.EditTrigger.AnyKeyPressed)
        for i in range(len(rows)):
            item=self.grid.item(i,0)
            item.setFlags(item.flags()&~Qt.ItemFlag.ItemIsEditable)
            if first_row is not None and getattr(rows[i],'source_row',i+2)==first_row:
                self.grid.setCurrentCell(i,1)
                self.grid.scrollToItem(item)
        layout.addWidget(self.grid,1)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText('Use corrections')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class ImportDialog(QDialog):
    def __init__(self,path,kind,existing,parent):
        super().__init__(parent)
        self.setWindowTitle('Map spreadsheet columns')
        self.resize(1000,720)
        self.headers,self.rows=read_table(path)
        self.kind,self.existing,self.records=kind,set(existing),[]
        self.svc=parent.svc
        layout=QVBoxLayout(self)
        layout.addWidget(note(f'{Path(path).name} · {len(self.rows)} rows · Check the source columns, then preview before saving.'))
        if kind=='contacts':
            layout.addWidget(note('A/C, Name and Email are required. Second Email is stored only and is not included when sending.'))
            layout.addWidget(note('Optional fields left unmapped keep their saved values when replacing an account. Map an empty column to clear a field.'))
        columns=CONTACT_COLUMNS if kind=='contacts' else [(key,key) for key in ('CustomerID','InvoiceNumber','PDFPath')]
        suggested=suggest_contact_mapping(self.headers) if kind=='contacts' else {header:header for header in self.headers}
        mapping_content=QWidget()
        mapping_content.setObjectName('importContent')
        mapping_content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        form=QFormLayout(mapping_content)
        form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.mapping={}
        for field,label in columns:
            combo=ManualComboBox()
            combo.addItem('Not mapped','')
            for header in self.headers:
                combo.addItem(header,header)
            if field in suggested:
                combo.setCurrentIndex(combo.findData(suggested[field]))
            combo.currentIndexChanged.connect(self.invalidate)
            self.mapping[field]=combo
            form.addRow(label,combo)
        self.mapping_scroll=QScrollArea()
        self.mapping_scroll.setObjectName('importScroll')
        self.mapping_scroll.setWidgetResizable(True)
        self.mapping_scroll.setMinimumHeight(140)
        self.mapping_scroll.setMaximumHeight(280)
        self.mapping_scroll.viewport().setObjectName('importViewport')
        self.mapping_scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        self.mapping_scroll.setWidget(mapping_content)
        layout.addWidget(self.mapping_scroll)
        actions=QHBoxLayout()
        actions.addWidget(button('Preview mapped records',self.preview))
        self.correct_button=button('Review / correct source rows',self.correct_source)
        actions.addWidget(self.correct_button)
        layout.addLayout(actions)
        self.preview_table=table([label for _,label in columns])
        layout.addWidget(self.preview_table,1)
        self.import_status=QLabel()
        self.import_status.setObjectName('importStatus')
        self.import_status.setWordWrap(True)
        layout.addWidget(self.import_status)
        self.issues=QPlainTextEdit()
        self.issues.setReadOnly(True)
        self.issues.setMaximumHeight(120)
        layout.addWidget(self.issues)
        self.replace=QCheckBox('I approve replacing the existing accounts listed above.')
        self.replace.hide()
        self.replace.toggled.connect(self.update_import_ready)
        layout.addWidget(self.replace)
        self.buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept_checked)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        layout.addWidget(self.buttons)
        self.conflicts=set()
        self.import_errors=[]
        self.set_import_status('Preview the mapped records to enable Save.')

    def set_import_status(self,text,state='pending'):
        self.import_status.setText(text)
        self.import_status.setProperty('state',state)
        self.import_status.style().unpolish(self.import_status)
        self.import_status.style().polish(self.import_status)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setToolTip(text)

    def update_import_ready(self,*args):
        ready=bool(self.records) and (not self.conflicts or self.replace.isChecked())
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(ready)
        if self.import_errors:
            count=len(self.import_errors)
            action='Use “Review / correct source rows” to fix the rows listed below.' if any(re.match(r'Row \d+:',error) for error in self.import_errors) else 'Check the mappings and errors below, then preview again.'
            self.set_import_status(f'Save blocked: {count} error'+('s' if count!=1 else '')+'. '+action,'error')
        elif self.records and not ready:
            self.set_import_status('Preview ready. Tick the replacement confirmation below to enable Save.')
        elif ready:
            self.set_import_status(f'Ready to save {len(self.records)} records. Shared email warnings do not block saving.','ready')

    def invalidate(self,*args):
        self.records=[]
        self.conflicts=set()
        self.import_errors=[]
        if hasattr(self,'buttons'):
            self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
            self.replace.setChecked(False)
            self.replace.hide()
            self.set_import_status('Column mapping changed. Click “Preview mapped records” again before saving.')

    def preview(self):
        try:
            mapping={k:v.currentData() for k,v in self.mapping.items() if v.currentData()}
            records,issues=(map_contacts if self.kind=='contacts' else map_invoices)(self.rows,mapping)
            if self.kind=='contacts':
                records,merge_issues=self.svc.preview_customers(records)
                issues.extend(merge_issues)
            errors=[i for i in issues if not i.startswith('Warning:')]
            self.import_errors=errors
            self.conflicts={r['id'] for r in records}&self.existing if self.kind=='contacts' else set()
            if self.conflicts:
                issues.append('Existing accounts (A/C) to replace: '+', '.join(sorted(self.conflicts)))
            self.replace.setVisible(bool(self.conflicts))
            self.replace.blockSignals(True)
            self.replace.setChecked(False)
            self.replace.blockSignals(False)
            self.records=records if not errors else []
            def value(record,key):
                if key not in record:
                    return '(unchanged)' if record['id'] in self.conflicts else ('Yes' if key=='active' else '')
                if key in ('to','second_email','cc','bcc'):
                    return joined(record[key])
                if key=='active':
                    return 'Yes' if record[key] else 'No'
                return record[key]
            rows=[[value(r,key) for key in ('id','name','address1','address2','address3','contact','to','second_email','cc','bcc','group','active')] for r in records] if self.kind=='contacts' else [[r['CustomerID'],r['InvoiceNumber'],r['PDFPath']] for r in records]
            fill(self.preview_table,rows)
            self.issues.setPlainText('\n'.join(issues) or f'{len(records)} records ready. Inspect the preview, then save.')
            self.update_import_ready()
        except Exception as exc:
            self.invalidate()
            self.issues.setPlainText(str(exc))
            self.import_errors=[str(exc)]
            self.update_import_ready()

    def correct_source(self):
        headers=list(dict.fromkeys(combo.currentData() for combo in self.mapping.values() if combo.currentData()))
        if not headers:
            QMessageBox.information(self,'Map columns first','Select the source columns before reviewing their values.')
            return
        error=re.search(r'Row (\d+):',self.issues.toPlainText())
        dialog=SourceRowsDialog(self.rows,headers,self,int(error.group(1)) if error else None)
        if dialog.exec()!=QDialog.DialogCode.Accepted:
            return
        for i,row in enumerate(self.rows):
            for j,header in enumerate(headers,1):
                row[header]=dialog.grid.item(i,j).text().strip()
        self.invalidate()
        self.preview()

    def accept_checked(self):
        if not self.records:
            return
        if self.conflicts and not self.replace.isChecked():
            QMessageBox.warning(self,'Review replacements','Confirm the listed account replacements before saving.')
            return
        self.accept()


class ReviewDialog(QDialog):
    def __init__(self,window,batch):
        super().__init__(window)
        self.owner,self.svc,self.batch=window,window.svc,batch
        self.setWindowTitle('Review outgoing emails · '+batch['id'])
        self.resize(1370,880)
        layout=QVBoxLayout(self)
        title=QLabel('Review your batch')
        title.setObjectName('title')
        layout.addWidget(title)
        cfg=batch['config']
        purpose={'mock':'Saved simulation — no email will be sent','live_test':'Saved controlled test','live':'Review before sending'}[cfg['mode']]
        layout.addWidget(note(f"{batch['id']}  ·  {purpose}  ·  From: {cfg['from_address']}  ·  {len(batch['messages'])} separate messages"))
        if batch.get('invoice_source')=='customer_folders':
            layout.addWidget(note('Invoice PDFs were read from each customer’s saved invoice folder. Check the listed invoice numbers and attachments below.'))
        splitter=QSplitter(Qt.Orientation.Vertical)
        self.grid=table(['Customer','From','To','Cc','Bcc','Subject','Invoice numbers','Attachments / count','Checks','Sending / Sent copy'])
        fill(self.grid,[[m['customer_name'],m['from_address'],joined(m['to']),joined(m['cc']),joined(m['bcc']),m['subject'],joined(m['invoice_numbers']),f"{len(m['attachments'])}: "+joined([a['name'] for a in m['attachments']]),joined(m['errors']+m['warnings']),message_state(m,cfg['mode'])+' / '+SENT_NAMES.get(m['sent_state'],m['sent_state'])] for m in batch['messages']])
        self.grid.itemSelectionChanged.connect(self.preview)
        splitter.addWidget(self.grid)
        bottom=QWidget()
        row=QHBoxLayout(bottom)
        self.text=QPlainTextEdit()
        self.text.setReadOnly(True)
        row.addWidget(self.text,3)
        attachments=QVBoxLayout()
        attachments.addWidget(QLabel('Approved attachment copies'))
        self.files=QListWidget()
        self.files.itemDoubleClicked.connect(lambda _item:self.owner.safe(self.open_attachment))
        attachments.addWidget(self.files,1)
        attachments.addWidget(button('Open selected attachment',lambda:self.owner.safe(self.open_attachment)))
        row.addLayout(attachments,1)
        splitter.addWidget(bottom)
        splitter.setSizes([270,360])
        layout.addWidget(splitter,1)
        self.check_running=False
        self.check_has_errors=False
        row=QHBoxLayout()
        self.dummy_run_button=button('Dummy run — no emails sent',lambda:self.owner.safe(self.dummy_run))
        row.addWidget(self.dummy_run_button)
        self.dummy_result=note('Check the whole batch without sending or queueing any email. Address checks cannot prove a mailbox exists.')
        row.addWidget(self.dummy_result,1)
        layout.addLayout(row)
        self.ack=QCheckBox('I have checked the sender, every recipient, the full message and the attachments for this batch.')
        layout.addWidget(self.ack)
        self.when=QLineEdit((datetime.now(ZoneInfo('Europe/Dublin'))+timedelta(hours=1)).strftime('%Y-%m-%d %H:%M'))
        row=QHBoxLayout()
        row.addWidget(QLabel('Schedule in Europe/Dublin:'))
        row.addWidget(self.when)
        row.addStretch()
        simulation=cfg['mode']=='mock'
        send_title='Run saved simulation' if simulation else ('Approve overdue batch' if batch['status']=='overdue' else 'Send now')
        self.send_button=button(send_title,lambda:self.owner.safe(lambda:self.approve(False)),True)
        self.schedule_button=button('Schedule simulation' if simulation else 'Schedule',lambda:self.owner.safe(lambda:self.approve(True)))
        self.update_approval_actions()
        row.addWidget(self.schedule_button)
        row.addWidget(self.send_button)
        row.addWidget(button('Close',self.reject))
        layout.addLayout(row)
        layout.addWidget(note('SMTP acceptance does not prove inbox delivery or reading. Scheduled sending requires this PC on, awake, connected and logged on.'))
        if batch['messages']:
            self.grid.selectRow(0)
            self.preview()

    def update_approval_actions(self):
        batch=self.svc.get_batch(self.batch['id'])
        ready=not self.check_running and not self.check_has_errors and not any(m['errors'] for m in batch['messages'])
        self.send_button.setEnabled(ready and batch['status'] in ('review','overdue'))
        self.schedule_button.setEnabled(ready and batch['status']=='review')

    def dummy_run(self):
        if self.check_running:
            return
        self.check_running=True
        self.dummy_run_button.setEnabled(False)
        self.dummy_run_button.setText('Checking all emails…')
        self.dummy_result.setText('Checking saved messages, addresses and attachment copies. No email will be sent.')
        self.update_approval_actions()
        def result(report):
            self.check_has_errors=not report['ok']
            summary=(f"{report['checked_messages']} of {report['message_count']} emails checked · "
                     f"{report['recipient_count']} recipients · {report['attachment_count']} attachments")
            self.dummy_result.setText(('Checks passed. ' if report['ok'] else 'Needs attention. ')+summary+'. No email sent or queued.')
            if not self.isVisible():
                return
            dialog=QMessageBox(self)
            dialog.setWindowTitle('Dummy run complete' if report['ok'] else 'Dummy run needs attention')
            dialog.setTextFormat(Qt.TextFormat.PlainText)
            dialog.setIcon(QMessageBox.Icon.Information if report['ok'] else QMessageBox.Icon.Warning)
            dialog.setText(('Checks passed.\n\n' if report['ok'] else 'Fix the issues below, then prepare a new review.\n\n')+summary+'\n\nNo email was sent or queued.')
            detail='The saved messages, recipient addresses and attachments were checked locally.'
            if report['errors']:
                detail+='\n\nIssues:\n'+'\n'.join(report['errors'][:3])
                if len(report['errors'])>3:
                    detail+=f"\nPlus {len(report['errors'])-3} more issues. Open Show Details for the full list."
            detail+='\n\nThese checks cannot confirm that a recipient mailbox exists or that an email will arrive in its inbox.'
            dialog.setInformativeText(detail)
            if report['errors'] or report['warnings']:
                dialog.setDetailedText('\n\n'.join(section for section in ('Issues:\n'+'\n'.join(report['errors']) if report['errors'] else '', 'Warnings:\n'+'\n'.join(report['warnings']) if report['warnings'] else '') if section))
            dialog.exec()
        def failed(error):
            self.check_has_errors=True
            self.dummy_result.setText('The dummy run could not finish. No email was sent or queued.')
            if self.isVisible():
                QMessageBox.warning(self,'Dummy run could not finish',error+'\n\nNo email was sent or queued.')
        def finished():
            self.check_running=False
            self.dummy_run_button.setText('Dummy run — no emails sent')
            self.dummy_run_button.setEnabled(True)
            self.update_approval_actions()
        self.owner.start_task(lambda:self.svc.check_batch(self.batch['id'],self.batch['review_digest']),result,on_error=failed,on_finished=finished)

    def current(self):
        index=self.grid.currentRow()
        return self.batch['messages'][index] if index>=0 else None

    def preview(self):
        m=self.current()
        if not m:
            return
        self.files.clear()
        for a in m['attachments']:
            self.files.addItem(f"{a['name']}  ·  {a['size']:,} bytes")
        if self.files.count():
            self.files.setCurrentRow(0)
        self.text.setPlainText('\n'.join([f"Customer: {m['customer_name']} ({m['customer_id']})",f"From: {m['from_address']}",f"Reply-To: {m.get('reply_to') or '(not set)'}",f"To: {joined(m['to'])}",f"Cc: {joined(m['cc'])}",f"Bcc: {joined(m['bcc'])}",f"Subject: {m['subject']}",f"Message-ID: {m['message_id']}",'',m['body'],'','REVIEW CHECKS',*m['errors'],*m['warnings'],'','RESULTS',json.dumps(m.get('result',{}),indent=2),'','ATTACHMENT INTEGRITY',*[a['name']+'\nSHA256: '+a['sha256'] for a in m['attachments']]]))

    def open_attachment(self):
        m=self.current()
        if not m or self.files.currentRow()<0:
            raise ValueError('Select an attachment first.')
        path=self.svc.attachment_path(m['id'],self.files.currentRow())
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            raise ValueError('No application is available to open this attachment.')

    def approve(self,scheduled):
        if self.check_running:
            return
        if not self.ack.isChecked():
            raise ValueError('Check the review confirmation before approving this batch.')
        mode=self.batch['config']['mode']
        when=self.when.text()+' Europe/Dublin' if scheduled else 'now'
        action='Run a saved simulation of' if mode=='mock' else ('Send controlled test' if mode=='live_test' else 'Send')
        question=f"{action} {len(self.batch['messages'])} emails {when}?\n\nFrom: {self.batch['config']['from_address']}\nApproval applies to the exact reviewed messages and attachments."
        if mode=='mock':
            question+='\n\nThis saved batch is a simulation. No email will be sent.'
        if not confirm(self,'Approve email batch',question):
            return
        if self.batch['status']=='overdue':
            self.svc.reapprove_overdue(self.batch['id'],self.batch['review_digest'])
        else:
            self.svc.approve_batch(self.batch['id'],self.batch['review_digest'],self.when.text() if scheduled else None)
        self.accept()
        self.owner.refresh_batches()
        if not scheduled:
            self.owner.run_queue()
        else:
            QMessageBox.information(self.owner,'Batch scheduled','The reviewed batch is queued. The Windows worker must be registered and the PC must be on, awake, connected and logged on.')


class InvoiceAccountDialog(QDialog):
    def __init__(self,entry,customers,parent):
        super().__init__(parent)
        self.setWindowTitle('Assign invoice to an account')
        self.resize(760,620)
        self.customers=[c for c in customers if c['active']]
        layout=QVBoxLayout(self)
        layout.addWidget(note(entry['filename']))
        layout.addWidget(note('Choose the account that owns this PDF. This assignment does not rename the file or send an email.'))
        self.search=QLineEdit()
        self.search.setPlaceholderText('Find account by venue name, A/C or email')
        self.search.textChanged.connect(self.filter_accounts)
        layout.addWidget(self.search)
        self.accounts=QListWidget()
        self.accounts.itemSelectionChanged.connect(self.validate)
        for customer in sorted(self.customers,key=lambda c:(c['name'].casefold(),c['id'])):
            item=QListWidgetItem(f"{customer['name']}  ·  {customer['id']}\n{joined(customer['to'])}")
            item.setData(Qt.ItemDataRole.UserRole,customer['id'])
            self.accounts.addItem(item)
            if customer['id']==entry.get('customer_id'):
                self.accounts.setCurrentItem(item)
        layout.addWidget(self.accounts,1)
        form=QFormLayout()
        self.number=QLineEdit(entry.get('invoice_number',''))
        self.invoice_date=QLineEdit(entry.get('invoice_date',''))
        self.invoice_date.setPlaceholderText('YYYY-MM-DD')
        self.number.textChanged.connect(self.validate)
        self.invoice_date.textChanged.connect(self.validate)
        form.addRow('Invoice number',self.number)
        form.addRow('Invoice date',self.invoice_date)
        layout.addLayout(form)
        self.status=note('')
        layout.addWidget(self.status)
        self.buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText('Use this account')
        self.buttons.accepted.connect(self.accept_checked)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.validate()

    def filter_accounts(self,text):
        term=text.casefold()
        for i in range(self.accounts.count()):
            item=self.accounts.item(i)
            item.setHidden(term not in item.text().casefold())
        if self.accounts.currentItem() and self.accounts.currentItem().isHidden():
            self.accounts.clearSelection()
            self.accounts.setCurrentRow(-1)
        self.validate()

    def validate(self,*args):
        if not hasattr(self,'buttons'):
            return False
        item=self.accounts.currentItem()
        problem=''
        if not item or item.isHidden():
            problem='Choose an active account.'
        elif not self.number.text().strip() or any(c in self.number.text() for c in '\r\n\x00'):
            problem='Enter the invoice number.'
        else:
            try:
                if date.fromisoformat(self.invoice_date.text().strip()).isoformat()!=self.invoice_date.text().strip():
                    raise ValueError()
            except ValueError:
                problem='Enter a valid invoice date as YYYY-MM-DD.'
        self.status.setText(problem or 'The account and invoice details will be used for this PDF.')
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(not problem)
        return not problem

    def assignment(self):
        return {'customer_id':self.accounts.currentItem().data(Qt.ItemDataRole.UserRole),'invoice_number':self.number.text().strip(),'invoice_date':self.invoice_date.text().strip()}

    def accept_checked(self):
        if self.validate():
            self.accept()


class MainWindow(QMainWindow):
    def __init__(self,store):
        super().__init__()
        self.store,self.svc=store,Service(store)
        self.jobs=[]
        self.customer_records=[]
        self.template_records=[]
        self.composers={}
        self.setWindowTitle('CEB Emailer · Central Entertainment Bureau')
        self.resize(1420,930)
        self.setMinimumSize(1100,760)
        self.setStyleSheet(STYLE)
        root=QWidget()
        row=QHBoxLayout(root)
        row.setContentsMargins(0,0,0,0)
        sidebar=QFrame()
        sidebar.setObjectName('sidebar')
        sidebar.setFixedWidth(245)
        nav=QVBoxLayout(sidebar)
        nav.setContentsMargins(16,25,16,20)
        logo=QSvgWidget(str(Path(__file__).parent/'assets'/'ceb-logo.svg'))
        logo.setFixedSize(211,64)
        nav.addWidget(logo)
        nav.addSpacing(15)
        nav.addWidget(QLabel('  CUSTOMER EMAIL'))
        nav.addSpacing(15)
        self.stack=QStackedWidget()
        self.nav_buttons=[]
        self.names=['Customers','Templates','New email batch','Invoices','Invoice batch','Scheduled batches','Sending history','Settings']
        for index,name in enumerate(self.names):
            item=button(name,lambda i=index:self.change_page(i))
            item.setCheckable(True)
            nav.addWidget(item)
            self.nav_buttons.append(item)
        nav.addStretch()
        nav.addWidget(QLabel('  CEB Emailer  /  1.0'))
        row.addWidget(sidebar)
        body=QWidget()
        layout=QVBoxLayout(body)
        layout.setContentsMargins(28,22,28,18)
        self.title=QLabel('Customers')
        self.title.setObjectName('title')
        layout.addWidget(self.title)
        self.mode_banner=QLabel()
        self.mode_banner.setObjectName('mode')
        layout.addWidget(self.mode_banner)
        layout.addSpacing(8)
        layout.addWidget(self.stack,1)
        row.addWidget(body,1)
        self.setCentralWidget(root)
        self.build_customers()
        self.build_templates()
        self.build_composer(False)
        self.build_invoices()
        self.build_composer(True)
        self.build_batches()
        self.build_history()
        self.build_settings()
        self.refresh()
        self.change_page(0)
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.refresh_status)
        self.timer.start(5000)

    def safe(self,fn):
        try:
            return fn()
        except Exception as exc:
            QMessageBox.warning(self,'CEB Emailer',str(exc))

    def action(self,text,fn,primary=False,*,danger=False):
        return button(text,lambda:self.safe(fn),primary,danger=danger)

    def change_page(self,index):
        if isinstance(index,str):
            index=self.names.index(index)
        self.stack.setCurrentIndex(index)
        self.title.setText(self.names[index])
        for i,b in enumerate(self.nav_buttons):
            b.setChecked(i==index)
        if self.names[index]=='Scheduled batches':
            self.refresh_batches()
        elif self.names[index]=='Sending history':
            self.refresh_history(apply_filters=False)
        elif self.names[index]=='Invoices' and self.invoice_entries and not self.invoice_scan_running:
            self.refresh_invoice_usage()

    def page(self):
        widget=QWidget()
        layout=QVBoxLayout(widget)
        layout.setContentsMargins(0,0,0,0)
        self.stack.addWidget(widget)
        return layout

    def start_task(self,fn,callback,*,on_error=None,on_progress=None,on_finished=None):
        task=Task(fn,self)
        task.callback=callback
        task.error_callback=on_error
        task.progress_callback=on_progress
        task.finished_callback=on_finished
        if on_progress:
            task.fn=lambda:fn(task.progress.emit)
        self.jobs.append(task)
        task.completed.connect(self.task_completed)
        task.failed.connect(self.task_failed)
        task.progress.connect(self.task_progress)
        task.finished.connect(self.task_finished)
        self.statusBar().showMessage('Working in the background…')
        task.start()

    @Slot(object)
    def task_completed(self,result):
        self.safe(lambda:self.sender().callback(result))

    @Slot(str)
    def task_failed(self,error):
        callback=self.sender().error_callback
        if callback:
            self.safe(lambda:callback(error))
        else:
            QMessageBox.warning(self,'Background work',error)

    @Slot(str)
    def task_progress(self,stage):
        callback=self.sender().progress_callback
        if callback:
            self.safe(lambda:callback(stage))

    @Slot()
    def task_finished(self):
        task=self.sender()
        if getattr(task,'is_queue',False):
            self.queue_running=False
        self.jobs.remove(task)
        if task.finished_callback:
            self.safe(task.finished_callback)
        task.deleteLater()
        self.statusBar().showMessage('Ready')
        self.refresh_status()

    def closeEvent(self,event):
        if self.jobs:
            QMessageBox.information(self,'Work in progress','Wait for the current queue or account test to finish before closing this window.')
            event.ignore()
        else:
            event.accept()

    def build_customers(self):
        layout=self.page()
        top=QHBoxLayout()
        self.customer_search=QLineEdit()
        self.customer_search.setPlaceholderText('Search account, venue, address, contact or email')
        self.customer_search.textChanged.connect(self.filter_customers)
        self.customer_group=ManualComboBox()
        self.customer_group.currentTextChanged.connect(self.filter_customers)
        top.addWidget(self.customer_search,1)
        top.addWidget(self.customer_group)
        top.addWidget(self.action('Import Excel / CSV',self.import_customers))
        top.addWidget(self.action('Load fictional samples',self.seed))
        layout.addLayout(top)
        split=QSplitter()
        self.customer_table=table(['A/C','Name','Address 1','Address 2','Address 3','Contact','Email','Second Email'])
        self.customer_table.itemSelectionChanged.connect(self.load_customer)
        split.addWidget(self.customer_table)
        editor=QWidget()
        editor.setMinimumWidth(330)
        editor_layout=QVBoxLayout(editor)
        editor_layout.setContentsMargins(0,0,0,0)
        self.customer_scroll=QScrollArea()
        self.customer_scroll.setObjectName('customerScroll')
        self.customer_scroll.setWidgetResizable(True)
        self.customer_scroll.viewport().setObjectName('customerViewport')
        self.customer_scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        content=QWidget()
        content.setObjectName('customerContent')
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        form=QFormLayout(content)
        form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        self.customer_fields={k:QLineEdit() for k in ('id','name','address1','address2','address3','contact','to','second_email','cc','bcc','group')}
        for k,label in [('id','A/C (Account)'),('name','Name (venue)'),('address1','Address 1'),('address2','Address 2'),('address3','Address 3'),('contact','Contact (name)'),('to','Email'),('second_email','Second Email')]:
            form.addRow(label,self.customer_fields[k])
        self.customer_fields['to'].setPlaceholderText('Required for sending')
        self.customer_fields['second_email'].setPlaceholderText('Stored only — not used when sending')
        form.addRow(note('Second Email is stored for reference. It is not added to outgoing messages.'))
        extra=QGroupBox('Additional sending options')
        extra_form=QFormLayout(extra)
        extra_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        for k,label in [('cc','Cc'),('bcc','Bcc'),('group','Group')]:
            extra_form.addRow(label,self.customer_fields[k])
        form.addRow(extra)
        self.customer_active=QCheckBox('Active customer')
        self.customer_active.setChecked(True)
        form.addRow(self.customer_active)
        form.addRow(note('Separate multiple addresses with semicolons. Cc and Bcc are included when sending.'))
        self.customer_scroll.setWidget(content)
        editor_layout.addWidget(self.customer_scroll,1)
        editor_layout.addWidget(self.action('New customer',self.new_customer))
        self.save_customer_button=self.action('Save customer',self.save_customer,True)
        editor_layout.addWidget(self.save_customer_button)
        self.delete_customer_button=self.action('Delete customer',self.delete_customer,danger=True)
        self.delete_customer_button.setEnabled(False)
        editor_layout.addWidget(self.delete_customer_button)
        split.addWidget(editor)
        split.setSizes([760,330])
        split.setStretchFactor(0,1)
        split.setStretchFactor(1,0)
        layout.addWidget(split,1)
        layout.addWidget(note('A/C is the stable account reference used to match invoices. Accounts sharing an email address stay separate.'))
        self.editing_customer=None
        self.customer_editor_mode='new'

    def refresh_customers(self,*,reload_editor=False):
        self.customer_records=self.svc.customers()
        group=self.customer_group.currentText()
        self.customer_group.blockSignals(True)
        self.customer_group.clear()
        self.customer_group.addItems(['All groups']+sorted({c['group'] for c in self.customer_records if c['group']}))
        self.customer_group.setCurrentText(group if group else 'All groups')
        self.customer_group.blockSignals(False)
        self.filter_customers(reload_editor=reload_editor)
        for parts in self.composers.values():
            self.populate_audience(parts)
        if getattr(self,'invoice_entries',None):
            self.render_invoices()

    def filter_customers(self,*args,reload_editor=False):
        previous=self.editing_customer
        term=self.customer_search.text().casefold()
        group=self.customer_group.currentText()
        self.visible_customers=[c for c in self.customer_records if (not term or term in json.dumps(c).casefold()) and (group in ('','All groups') or c['group']==group)]
        index=next((i for i,c in enumerate(self.visible_customers) if c['id']==previous),-1)
        if index<0 and self.visible_customers and (args or previous is not None):
            index=0
        blocked=self.customer_table.blockSignals(True)
        try:
            self.customer_table.clearSelection()
            self.customer_table.setCurrentCell(-1,-1)
            fill(self.customer_table,[[c['id'],c['name'],c.get('address1',''),c.get('address2',''),c.get('address3',''),c.get('contact',''),joined(c['to']),joined(c.get('second_email',[]))] for c in self.visible_customers])
            for row,customer in enumerate(self.visible_customers):
                self.customer_table.item(row,0).setData(Qt.ItemDataRole.UserRole,customer['id'])
            if index>=0:
                self.customer_table.setCurrentCell(index,0)
                self.customer_table.selectRow(index)
        finally:
            self.customer_table.blockSignals(blocked)
        if index>=0:
            if reload_editor or self.visible_customers[index]['id']!=previous or self.customer_editor_mode!='saved':
                self.load_customer()
        elif args or previous is not None or self.customer_editor_mode!='new':
            self.clear_customer_editor()

    def selected_customer(self):
        rows=self.customer_table.selectionModel().selectedRows()
        if len(rows)!=1:
            return None
        item=self.customer_table.item(rows[0].row(),0)
        if not item or item.text()!=item.data(Qt.ItemDataRole.UserRole):
            return None
        return next((c for c in self.visible_customers if c['id']==item.data(Qt.ItemDataRole.UserRole)),None)

    def load_customer(self):
        customer=self.selected_customer()
        if customer is None:
            self.clear_customer_editor()
            return
        self.editing_customer=customer['id']
        self.customer_editor_mode='saved'
        for key,widget in self.customer_fields.items():
            widget.setEnabled(True)
            widget.setText(joined(customer.get(key,[])) if key in ('to','second_email','cc','bcc') else customer.get(key,''))
        self.customer_fields['id'].setReadOnly(True)
        self.customer_active.setEnabled(True)
        self.customer_active.setChecked(customer['active'])
        self.save_customer_button.setEnabled(True)
        self.delete_customer_button.setEnabled(True)

    def clear_customer_editor(self,*,new=False):
        self.editing_customer=None
        self.customer_editor_mode='new' if new else 'empty'
        for w in self.customer_fields.values():
            w.clear()
            w.setEnabled(new)
        self.customer_fields['id'].setReadOnly(False)
        self.customer_active.setEnabled(new)
        self.customer_active.setChecked(True)
        self.save_customer_button.setEnabled(new)
        self.delete_customer_button.setEnabled(False)

    def new_customer(self):
        blocked=self.customer_table.blockSignals(True)
        self.customer_table.clearSelection()
        self.customer_table.setCurrentCell(-1,-1)
        self.customer_table.blockSignals(blocked)
        self.clear_customer_editor(new=True)

    def save_customer(self):
        data={k:w.text().strip() for k,w in self.customer_fields.items()}
        if self.editing_customer is not None:
            selected=self.selected_customer()
            if not selected or selected['id']!=self.editing_customer or data['id']!=self.editing_customer:
                raise ValueError('Select the account again before saving; the selection and displayed A/C must agree.')
        elif self.customer_editor_mode!='new':
            raise ValueError('Select an account or click New customer before saving.')
        if self.editing_customer is None and any(c['id']==data['id'] for c in self.customer_records):
            raise ValueError('That account (A/C) already exists. Select its row to edit it.')
        data['active']=self.customer_active.isChecked()
        self.svc.save_customer(data)
        self.editing_customer=data['id']
        self.customer_fields['id'].setReadOnly(True)
        self.delete_customer_button.setEnabled(True)
        self.refresh_customers(reload_editor=True)
        self.statusBar().showMessage('Customer saved',4000)

    def delete_customer(self):
        customer=self.selected_customer()
        if not customer or customer['id']!=self.editing_customer or self.customer_fields['id'].text()!=self.editing_customer:
            raise ValueError('Select a saved customer to delete.')
        if confirm_delete(self,'customer',f"{customer['name']} ({customer['id']})",'This removes the customer from the customer list. Reviewed emails and sending history keep their saved details. Cancel any queued emails separately.'):
            self.svc.delete_customer(customer['id'])
            self.new_customer()
            self.refresh_customers()
            self.statusBar().showMessage('Customer deleted',4000)

    def import_customers(self):
        path,_=QFileDialog.getOpenFileName(self,'Import customers','','Spreadsheets (*.xlsx *.csv)')
        if path:
            dialog=ImportDialog(path,'contacts',[c['id'] for c in self.customer_records],self)
            if dialog.exec()==QDialog.DialogCode.Accepted:
                self.svc.import_customers(dialog.records)
                self.new_customer()
                self.refresh_customers()

    def seed(self):
        if confirm(self,'Load fictional samples','Add fictional demo customers and templates? This will not send or approve email.'):
            self.svc.seed_demo()
            self.refresh()

    def build_templates(self):
        layout=self.page()
        layout.addWidget(note('Use {greeting_name} for the Contact name, falling back to the company name. {customer_name} always uses the company name. Also supported: {customer_id} and {invoice_numbers}. Your Settings signature is added at review.'))
        row=QHBoxLayout()
        self.template_list=QListWidget()
        self.template_list.currentRowChanged.connect(self.load_template)
        row.addWidget(self.template_list,1)
        editor=QWidget()
        form=QFormLayout(editor)
        self.template_name=QLineEdit()
        self.template_subject=QLineEdit()
        self.template_body=QPlainTextEdit()
        form.addRow('Template name',self.template_name)
        form.addRow('Subject',self.template_subject)
        form.addRow('Message',self.template_body)
        form.addRow(self.action('New template',self.new_template))
        form.addRow(self.action('Save template',self.save_template,True))
        self.delete_template_button=self.action('Delete template',self.delete_template,danger=True)
        self.delete_template_button.setEnabled(False)
        form.addRow(self.delete_template_button)
        row.addWidget(editor,3)
        layout.addLayout(row,1)
        self.editing_template=None

    def refresh_templates(self):
        self.template_records=self.svc.templates()
        self.template_list.blockSignals(True)
        self.template_list.clear()
        self.template_list.addItems([t['name'] for t in self.template_records])
        self.template_list.blockSignals(False)
        for parts in self.composers.values():
            combo=parts['template']
            combo.blockSignals(True)
            combo.clear()
            combo.addItem('Write a new message',None)
            if parts['invoice']:
                combo.addItem('Standard invoice email','__standard_invoice__')
            for t in self.template_records:
                combo.addItem(t['name'],t['id'])
            combo.blockSignals(False)
        self.invoice_template.blockSignals(True)
        self.invoice_template.clear()
        self.invoice_template.addItem('Standard invoice email','')
        for template in self.template_records:
            self.invoice_template.addItem(template['name'],template['id'])
        preferred=self.store.get_preference('invoice_template_id','')
        index=self.invoice_template.findData(preferred)
        self.invoice_template.setCurrentIndex(max(0,index))
        self.invoice_template.blockSignals(False)

    def load_template(self,index):
        if index<0 or index>=len(self.template_records):
            return
        t=self.template_records[index]
        self.editing_template=t['id']
        self.template_name.setText(t['name'])
        self.template_subject.setText(t['subject'])
        self.template_body.setPlainText(t['body'])
        self.delete_template_button.setEnabled(True)

    def new_template(self):
        self.editing_template=None
        self.template_list.setCurrentRow(-1)
        self.template_name.clear()
        self.template_subject.clear()
        self.template_body.clear()
        self.delete_template_button.setEnabled(False)

    def save_template(self):
        data=dict(id=self.editing_template or uuid.uuid4().hex,name=self.template_name.text(),subject=self.template_subject.text(),body=self.template_body.toPlainText())
        self.svc.save_template(data)
        self.editing_template=data['id']
        self.delete_template_button.setEnabled(True)
        self.refresh_templates()

    def delete_template(self):
        template=next((t for t in self.template_records if t['id']==self.editing_template),None)
        if not template:
            raise ValueError('Select a saved template to delete.')
        if confirm_delete(self,'template',template['name'],'This removes the reusable template. Reviewed emails keep their saved subject and message.'):
            self.svc.delete_template(template['id'])
            self.new_template()
            self.refresh_templates()
            self.statusBar().showMessage('Template deleted',4000)

    def build_invoices(self):
        layout=self.page()
        saved=self.store.get_preference('invoice_workspace',{})
        self.invoice_workspace=saved if isinstance(saved,dict) else {}
        self.invoice_workspace.setdefault('assignments',{})
        self.invoice_entries=[]
        self.visible_invoices=[]
        self.invoice_scan_running=False
        layout.addWidget(note('Choose the folder for this month’s invoice PDFs. Check the account beside each file before opening the email draft.'))
        row=QHBoxLayout()
        self.invoice_root=QLineEdit(str(self.invoice_workspace.get('folder','')))
        self.invoice_root.setReadOnly(True)
        self.invoice_root.setPlaceholderText('Choose the folder containing this month’s PDFs')
        row.addWidget(self.invoice_root,1)
        self.invoice_choose=self.action('Choose folder',self.choose_invoice_folder)
        self.invoice_scan=self.action('Refresh folder',self.scan_invoices)
        row.addWidget(self.invoice_choose)
        row.addWidget(self.invoice_scan)
        layout.addLayout(row)
        options=QHBoxLayout()
        options.addWidget(QLabel('Invoice month'))
        self.invoice_month=ManualComboBox()
        self.invoice_month.addItem('Scan a folder first','')
        self.invoice_month.currentIndexChanged.connect(self.invoice_month_changed)
        options.addWidget(self.invoice_month)
        options.addWidget(QLabel('Default email'))
        self.invoice_template=ManualComboBox()
        self.invoice_template.currentIndexChanged.connect(self.remember_invoice_template)
        options.addWidget(self.invoice_template,1)
        layout.addLayout(options)
        self.invoice_table=table(['Include','Company / PDF','Matched account / A/C','Invoice / date','Status'])
        self.invoice_table.verticalHeader().setDefaultSectionSize(72)
        for column in (1,2,4):
            self.invoice_table.horizontalHeader().setSectionResizeMode(column,QHeaderView.ResizeMode.Stretch)
        self.invoice_table.horizontalHeader().setStretchLastSection(False)
        self.invoice_table.itemChanged.connect(self.invoice_selection_changed)
        self.invoice_table.itemSelectionChanged.connect(self.update_invoice_controls)
        self.invoice_table.itemDoubleClicked.connect(lambda _item:self.safe(self.assign_invoice_account))
        layout.addWidget(self.invoice_table,1)
        row=QHBoxLayout()
        self.invoice_assign=self.action('Assign account / correct details',self.assign_invoice_account)
        self.invoice_open=self.action('Open selected PDF',self.open_invoice_pdf)
        row.addWidget(self.invoice_assign,2)
        row.addWidget(self.invoice_open,1)
        row.addWidget(self.action('Select matched',lambda:self.select_invoices(True)),1)
        row.addWidget(self.action('Clear selection',lambda:self.select_invoices(False)),1)
        layout.addLayout(row)
        self.invoice_summary=QLabel()
        self.invoice_summary.setObjectName('importStatus')
        self.invoice_summary.setWordWrap(True)
        layout.addWidget(self.invoice_summary)
        row=QHBoxLayout()
        row.addWidget(note('Only checked PDFs are included. Unmatched names need an account assignment. Issue invoices opens a draft; sending still requires review.'))
        self.invoice_issue=self.action('Issue invoices',self.issue_invoices,True)
        row.addWidget(self.invoice_issue)
        layout.addLayout(row)
        self.set_invoice_summary('Choose a folder, or refresh the remembered folder to list its PDFs.')
        self.update_invoice_controls()

    def set_invoice_summary(self,text,state='pending'):
        self.invoice_summary.setText(text)
        self.invoice_summary.setProperty('state',state)
        self.invoice_summary.style().unpolish(self.invoice_summary)
        self.invoice_summary.style().polish(self.invoice_summary)

    def save_invoice_workspace(self):
        self.invoice_workspace['folder']=self.invoice_root.text()
        self.invoice_workspace['month']=self.invoice_month.currentData() or ''
        self.store.save_preference('invoice_workspace',self.invoice_workspace)

    def remember_invoice_template(self,*args):
        self.store.save_preference('invoice_template_id',self.invoice_template.currentData() or '')

    def choose_invoice_folder(self):
        if self.invoice_scan_running:
            return
        folder=QFileDialog.getExistingDirectory(self,'Choose monthly invoice PDF folder',self.invoice_root.text())
        if not folder:
            return
        same=folder==self.invoice_root.text()
        self.invoice_root.setText(folder)
        self.scan_invoices(preferred_month=self.invoice_month.currentData() if same else '')

    def scan_invoices(self,*,preferred_month=None,keep_selection=None):
        if self.invoice_scan_running:
            return
        folder=self.invoice_root.text()
        if not folder.strip():
            raise ValueError('Choose an invoice PDF folder first.')
        preferred=preferred_month if preferred_month is not None else (self.invoice_month.currentData() or self.invoice_workspace.get('month',''))
        customers=deepcopy(self.customer_records)
        assignments=deepcopy(self.invoice_workspace.get('assignments',{}))
        self.invoice_entries=[]
        self.visible_invoices=[]
        fill(self.invoice_table,[])
        self.invoice_scan_running=True
        self.set_invoice_summary('Reading PDF filenames and checking account matches…')
        self.update_invoice_controls()
        def scan():
            root=invoice_folder(folder)
            entries=scan_invoice_folder(root,customers,assignments.get(str(root),{}))
            usage=self.svc.invoice_usage(entries)
            for entry in entries:
                entry['previous_batches']=usage.get(entry['sha256'],[])
            return str(root),entries
        def loaded(result):
            root,entries=result
            self.invoice_root.setText(root)
            self.invoice_entries=entries
            months=sorted({entry['month'] for entry in entries if entry['month']},reverse=True)
            self.invoice_month.blockSignals(True)
            self.invoice_month.clear()
            for month in months:
                self.invoice_month.addItem(datetime.strptime(month,'%Y-%m').strftime('%B %Y'),month)
            if any(not entry['month'] for entry in entries):
                self.invoice_month.addItem('Needs date / filename details','undated')
            if not entries:
                self.invoice_month.addItem('No PDFs found','')
            wanted=self.invoice_month.findData(preferred)
            self.invoice_month.setCurrentIndex(wanted if wanted>=0 else 0)
            self.invoice_month.blockSignals(False)
            self.save_invoice_workspace()
            self.render_invoices(reset_selection=keep_selection is None,checked_keys=keep_selection)
        def failed(error):
            self.set_invoice_summary('Cannot read invoice folder: '+error,'error')
        def finished():
            self.invoice_scan_running=False
            self.update_invoice_controls()
        self.start_task(scan,loaded,on_error=failed,on_finished=finished)

    def invoice_month_changed(self,*args):
        if not hasattr(self,'invoice_table'):
            return
        self.save_invoice_workspace()
        self.render_invoices(reset_selection=True)

    def invoice_entry_errors(self,entry):
        errors=list(entry['errors'])
        customer=next((c for c in self.customer_records if c['id']==entry.get('customer_id') and c['active']),None)
        if not customer:
            errors.append('Choose an active account')
        if not entry.get('sha256'):
            errors.append('PDF is unavailable')
        return errors

    def render_invoices(self,*,reset_selection=False,checked_keys=None):
        selected=checked_keys if checked_keys is not None else {(entry['relative_path'],entry['sha256']) for i,entry in enumerate(self.visible_invoices) if self.invoice_table.item(i,0) and self.invoice_table.item(i,0).checkState()==Qt.CheckState.Checked}
        month=self.invoice_month.currentData()
        self.visible_invoices=[entry for entry in self.invoice_entries if (entry['month']==month or (month=='undated' and not entry['month']))]
        customers={c['id']:c for c in self.customer_records}
        rows=[]
        for entry in self.visible_invoices:
            customer=customers.get(entry.get('customer_id'),{})
            problems=self.invoice_entry_errors(entry)
            status='; '.join(dict.fromkeys(problems)) if problems else entry['status']
            if entry.get('previous_batches'):
                status+=' · Already sent or queued — check history before reissuing'
            rows.append(['',(entry['company'] or 'Invoice details needed')+'\n'+entry['filename'],customer.get('name','Unassigned')+'\n'+entry.get('customer_id',''),entry['invoice_number']+'\n'+entry['invoice_date'],status])
        fill(self.invoice_table,rows)
        self.invoice_table.blockSignals(True)
        for i,entry in enumerate(self.visible_invoices):
            item=self.invoice_table.item(i,0)
            flags=item.flags()|Qt.ItemFlag.ItemIsUserCheckable
            if self.invoice_entry_errors(entry):
                flags&=~Qt.ItemFlag.ItemIsUserCheckable
            item.setFlags(flags)
            checked=(not entry.get('previous_batches')) if reset_selection else (entry['relative_path'],entry['sha256']) in selected
            item.setCheckState(Qt.CheckState.Checked if checked and not self.invoice_entry_errors(entry) else Qt.CheckState.Unchecked)
            item.setText('')
        self.invoice_table.blockSignals(False)
        self.invoice_selection_changed()

    def refresh_invoice_usage(self):
        usage=self.svc.invoice_usage(self.invoice_entries)
        newly_used=set()
        for entry in self.invoice_entries:
            previous={record['batch_id'] for record in entry.get('previous_batches',[])}
            current=usage.get(entry['sha256'],[])
            if {record['batch_id'] for record in current}-previous:
                newly_used.add((entry['relative_path'],entry['sha256']))
            entry['previous_batches']=current
        selected={(entry['relative_path'],entry['sha256']) for entry in self.selected_invoice_entries()}
        self.render_invoices(checked_keys=selected-newly_used)
        return bool(selected & newly_used)

    def selected_invoice_entries(self):
        return [entry for i,entry in enumerate(self.visible_invoices) if self.invoice_table.item(i,0).checkState()==Qt.CheckState.Checked]

    def invoice_selection_changed(self,*args):
        selected=self.selected_invoice_entries()
        accounts={entry['customer_id'] for entry in selected}
        unresolved=sum(bool(self.invoice_entry_errors(entry)) for entry in self.visible_invoices)
        keys=[(entry['customer_id'],entry['invoice_number'].casefold()) for entry in selected]
        duplicate=len(keys)!=len(set(keys))
        hashes=[entry['sha256'] for entry in selected]
        duplicate_contents=len(hashes)!=len(set(hashes))
        self.invoice_duplicate_selection=duplicate or duplicate_contents
        if duplicate_contents:
            self.set_invoice_summary('The same PDF contents are selected more than once. Uncheck the duplicate copy before issuing.','error')
        elif duplicate:
            self.set_invoice_summary('Two selected PDFs have the same invoice number for one account. Uncheck the duplicate before issuing.','error')
        elif self.visible_invoices:
            text=f'{len(selected)} of {len(self.visible_invoices)} PDFs selected · {len(accounts)} accounts'
            if unresolved:
                text+=f' · {unresolved} need an account or corrected details and are not included'
            undated=sum(not entry['month'] for entry in self.invoice_entries)
            if undated and self.invoice_month.currentData()!='undated':
                text+=f' · {undated} other PDFs need dates: choose “Needs date / filename details”'
            if any(entry.get('previous_batches') for entry in selected):
                text+=' · Previously sent/queued PDFs selected: check history before reissuing'
            self.set_invoice_summary(text,'ready' if selected and not unresolved else 'pending')
        elif self.invoice_entries:
            self.set_invoice_summary('No invoice PDFs for the selected month.')
        else:
            self.set_invoice_summary('No invoice PDFs listed. Choose a folder or refresh it.')
        self.update_invoice_controls()

    def update_invoice_controls(self,*args):
        busy=self.invoice_scan_running
        index=self.invoice_table.currentRow()
        entry=self.visible_invoices[index] if 0<=index<len(self.visible_invoices) else None
        self.invoice_choose.setEnabled(not busy)
        self.invoice_scan.setEnabled(not busy and bool(self.invoice_root.text()))
        self.invoice_month.setEnabled(not busy and bool(self.invoice_entries))
        self.invoice_assign.setEnabled(not busy and bool(entry and entry.get('sha256')))
        self.invoice_open.setEnabled(not busy and bool(entry and entry.get('sha256')))
        self.invoice_issue.setEnabled(not busy and bool(self.selected_invoice_entries()) and not getattr(self,'invoice_duplicate_selection',False))

    def current_invoice(self):
        index=self.invoice_table.currentRow()
        if index<0 or index>=len(self.visible_invoices):
            raise ValueError('Select an invoice row first.')
        return self.visible_invoices[index]

    def assign_invoice_account(self):
        entry=self.current_invoice()
        if not entry.get('sha256'):
            raise ValueError('Make this PDF available and refresh the folder first.')
        dialog=InvoiceAccountDialog(entry,self.customer_records,self)
        if dialog.exec()!=QDialog.DialogCode.Accepted:
            return
        assignment=dialog.assignment()|{'sha256':entry['sha256']}
        checked={(item['relative_path'],item['sha256']) for item in self.selected_invoice_entries()}
        if not entry.get('previous_batches'):
            checked.add((entry['relative_path'],entry['sha256']))
        root=str(invoice_folder(self.invoice_root.text()))
        self.invoice_workspace['assignments'].setdefault(root,{})[entry['relative_path']]=assignment
        self.save_invoice_workspace()
        self.scan_invoices(preferred_month=assignment['invoice_date'][:7],keep_selection=checked)

    def open_invoice_pdf(self):
        entry=self.current_invoice()
        path=invoice_path(invoice_folder(self.invoice_root.text()),entry['relative_path'])
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            raise ValueError('No application is available to open this PDF.')

    def select_invoices(self,selected):
        self.invoice_table.blockSignals(True)
        for i,entry in enumerate(self.visible_invoices):
            item=self.invoice_table.item(i,0)
            include=selected and not self.invoice_entry_errors(entry) and not entry.get('previous_batches')
            item.setCheckState(Qt.CheckState.Checked if include else Qt.CheckState.Unchecked)
        self.invoice_table.blockSignals(False)
        self.invoice_selection_changed()

    def issue_invoices(self):
        if self.invoice_scan_running:
            return
        if self.refresh_invoice_usage():
            raise ValueError('Some checked PDFs have already been sent or queued. They have been unchecked. Check Sending history before selecting them again.')
        selected=deepcopy(self.selected_invoice_entries())
        if not selected:
            raise ValueError('Check the invoice PDFs to include first.')
        if any(self.invoice_entry_errors(entry) for entry in selected) or self.invoice_duplicate_selection:
            raise ValueError('Correct the selected invoice accounts and details first.')
        parts=self.composers[True]
        parts['folder_entries']=selected
        parts['workspace_month']=self.invoice_month.currentData()
        parts['rows']=[{'CustomerID':entry['customer_id'],'InvoiceNumber':entry['invoice_number'],'PDFPath':entry['relative_path']} for entry in selected]
        parts['root'].setText(self.invoice_root.text())
        parts['root'].setReadOnly(True)
        parts['choose_root'].setEnabled(False)
        parts['folder_help'].setText('These PDFs were selected in Invoices. Return there to change the folder, month or account assignments.')
        parts['manifest'].setText(f"{self.invoice_month.currentText()} · {len(selected)} selected PDFs · {len({entry['customer_id'] for entry in selected})} accounts")
        parts['files'].clear()
        self.update_attachment_controls(parts)
        parts['search'].clear()
        self.populate_audience(parts)
        ids={entry['customer_id'] for entry in selected}
        parts['audience'].blockSignals(True)
        for i in range(parts['audience'].count()):
            item=parts['audience'].item(i)
            item.setCheckState(Qt.CheckState.Checked if item.data(Qt.ItemDataRole.UserRole) in ids else Qt.CheckState.Unchecked)
        parts['audience'].blockSignals(False)
        self.update_audience_count(parts)
        template_id=self.invoice_template.currentData()
        parts['template'].setCurrentIndex(parts['template'].findData(template_id or '__standard_invoice__'))
        template=next((t for t in self.template_records if t['id']==template_id),None)
        parts['subject'].setText(template['subject'] if template else INVOICE_SUBJECT)
        parts['body'].setPlainText(template['body'] if template else INVOICE_BODY)
        self.update_invoice_files(parts)
        self.change_page('Invoice batch')
        parts['scroll'].verticalScrollBar().setValue(0)
        self.statusBar().showMessage('Invoice draft ready. Prepare the review to check every email and PDF before sending.',10000)

    def build_composer(self,invoice):
        layout=self.page()
        parts={'invoice':invoice,'rows':[]}
        self.composers[invoice]=parts
        split=QSplitter()
        audience=QWidget()
        column=QVBoxLayout(audience)
        column.addWidget(QLabel('Choose active customers'))
        parts['search']=QLineEdit()
        parts['search'].setPlaceholderText('Search name or group')
        parts['search'].textChanged.connect(lambda _text:self.filter_audience(parts))
        column.addWidget(parts['search'])
        parts['audience']=QListWidget()
        parts['audience'].itemChanged.connect(lambda _item:self.update_audience_count(parts))
        column.addWidget(parts['audience'],1)
        parts['count']=note('0 customers selected')
        column.addWidget(parts['count'])
        row=QHBoxLayout()
        row.addWidget(self.action('Select visible',lambda:self.select_audience(parts,True)))
        row.addWidget(self.action('Clear',lambda:self.select_audience(parts,False)))
        column.addLayout(row)
        split.addWidget(audience)
        editor=QWidget()
        editor_layout=QVBoxLayout(editor)
        editor_layout.setContentsMargins(0,0,0,0)
        scroll=QScrollArea()
        scroll.setObjectName('composerScroll')
        scroll.setWidgetResizable(True)
        scroll.viewport().setObjectName('composerViewport')
        scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        content=QWidget()
        content.setObjectName('composerContent')
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        form=QVBoxLayout(content)
        form.setContentsMargins(16,16,16,16)
        form.setSpacing(10)
        form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        parts['scroll']=scroll
        parts['sender']=note('')
        form.addWidget(parts['sender'])
        parts['template']=ManualComboBox()
        parts['template'].currentIndexChanged.connect(lambda _index:self.apply_template(parts))
        form.addWidget(parts['template'])
        parts['subject']=QLineEdit()
        parts['subject'].setPlaceholderText('Email subject')
        form.addWidget(parts['subject'])
        parts['body']=QPlainTextEdit()
        parts['body'].setPlaceholderText('Hello {greeting_name},\n\nWrite your message here…')
        parts['body'].setMinimumHeight(160)
        form.addWidget(parts['body'],1)
        form.addWidget(note('Greeting: {greeting_name} uses the Contact name when available, otherwise the company name.'))
        if invoice:
            group=QGroupBox('Exact invoice mapping')
            box=QVBoxLayout(group)
            parts['root']=QLineEdit()
            parts['root'].setPlaceholderText('Folder containing the invoice PDFs')
            row=QHBoxLayout()
            row.addWidget(parts['root'],1)
            parts['choose_root']=self.action('Choose folder',lambda:self.choose_root(parts))
            row.addWidget(parts['choose_root'])
            box.addLayout(row)
            parts['folder_help']=note('PDFPath in the mapping is relative to the folder selected above.')
            box.addWidget(parts['folder_help'])
            parts['manifest']=note('No invoice mapping loaded')
            box.addWidget(parts['manifest'])
            parts['invoice_files']=QListWidget()
            parts['invoice_files'].setMinimumHeight(80)
            parts['invoice_files'].setMaximumHeight(140)
            parts['invoice_files'].itemSelectionChanged.connect(lambda:parts['invoice_file_open'].setEnabled(parts['invoice_files'].currentRow()>=0))
            parts['invoice_files'].itemDoubleClicked.connect(lambda _item:self.safe(lambda:self.open_mapped_invoice(parts)))
            box.addWidget(parts['invoice_files'])
            parts['invoice_file_open']=self.action('Open selected invoice PDF',lambda:self.open_mapped_invoice(parts))
            parts['invoice_file_open'].setEnabled(False)
            box.addWidget(parts['invoice_file_open'])
            box.addWidget(self.action('Import and review spreadsheet mapping',lambda:self.import_invoices(parts)))
            form.addWidget(group)
        attachments=QGroupBox('Shared attachments')
        box=QVBoxLayout(attachments)
        box.setSpacing(10)
        box.addWidget(note('These files are included for every selected customer. Invoice PDFs come from the invoice mapping.' if invoice else 'These files are included for every selected customer.'))
        parts['files']=QListWidget()
        parts['files'].setMinimumHeight(130)
        parts['files'].setMaximumHeight(190)
        parts['files'].itemSelectionChanged.connect(lambda:self.update_attachment_controls(parts))
        parts['files'].itemDoubleClicked.connect(lambda _item:self.safe(lambda:self.open_source_attachment(parts)))
        box.addWidget(parts['files'])
        parts['attachment_count']=note('No shared attachments selected')
        box.addWidget(parts['attachment_count'])
        row=QHBoxLayout()
        parts['add_file']=self.action('Add documents',lambda:self.add_files(parts))
        row.addWidget(parts['add_file'])
        parts['open_file']=self.action('Open selected',lambda:self.open_source_attachment(parts))
        parts['remove_file']=self.action('Remove selected',lambda:self.remove_file(parts))
        row.addWidget(parts['open_file'])
        row.addWidget(parts['remove_file'])
        row.addStretch()
        box.addLayout(row)
        form.addWidget(attachments)
        self.update_attachment_controls(parts)
        scroll.setWidget(content)
        editor_layout.addWidget(scroll,1)
        parts['prepare']=self.action('Prepare batch for review',lambda:self.prepare(parts),True)
        editor_layout.addWidget(parts['prepare'])
        split.addWidget(editor)
        split.setSizes([300,750])
        layout.addWidget(split,1)
        layout.addWidget(note('One email per customer. Review does not send anything. Each approval preserves the exact recipients, message and attachment bytes.'))

    def populate_audience(self,parts):
        listing=parts['audience']
        selected={listing.item(i).data(Qt.ItemDataRole.UserRole) for i in range(listing.count()) if listing.item(i).checkState()==Qt.CheckState.Checked}
        listing.blockSignals(True)
        listing.clear()
        for c in self.customer_records:
            if c['active']:
                item=QListWidgetItem(f"{c['name']}\n{c['id']} · {c['group'] or 'No group'}")
                item.setData(Qt.ItemDataRole.UserRole,c['id'])
                item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if c['id'] in selected else Qt.CheckState.Unchecked)
                listing.addItem(item)
        listing.blockSignals(False)
        self.update_audience_count(parts)
        self.filter_audience(parts)

    def update_audience_count(self,parts):
        count=sum(parts['audience'].item(i).checkState()==Qt.CheckState.Checked for i in range(parts['audience'].count()))
        parts['count'].setText(f'{count} customers selected · {count} separate emails')
        if parts['invoice'] and 'invoice_files' in parts:
            self.update_invoice_files(parts)

    def update_invoice_files(self,parts):
        ids={parts['audience'].item(i).data(Qt.ItemDataRole.UserRole) for i in range(parts['audience'].count()) if parts['audience'].item(i).checkState()==Qt.CheckState.Checked}
        customers={c['id']:c for c in self.customer_records}
        parts['invoice_files'].clear()
        for row in parts['rows']:
            if row['CustomerID'] not in ids:
                continue
            customer=customers.get(row['CustomerID'],{})
            item=QListWidgetItem(f"{customer.get('name',row['CustomerID'])} ({row['CustomerID']}) · {row['InvoiceNumber']}\n{row['PDFPath']}")
            item.setData(Qt.ItemDataRole.UserRole,row['PDFPath'])
            item.setToolTip(item.text())
            parts['invoice_files'].addItem(item)
        if parts['invoice_files'].count():
            parts['invoice_files'].setCurrentRow(0)
        parts['invoice_file_open'].setEnabled(parts['invoice_files'].currentRow()>=0)

    def open_mapped_invoice(self,parts):
        item=parts['invoice_files'].currentItem()
        if not item:
            raise ValueError('Select an invoice PDF first.')
        root=invoice_folder(parts['root'].text())
        path=Path(item.data(Qt.ItemDataRole.UserRole))
        path=(root/path).resolve() if not path.is_absolute() else path.resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError('This invoice PDF is no longer available inside the selected folder.')
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            raise ValueError('No application is available to open this PDF.')

    def filter_audience(self,parts):
        term=parts['search'].text().casefold()
        for i in range(parts['audience'].count()):
            item=parts['audience'].item(i)
            item.setHidden(term not in item.text().casefold())

    def select_audience(self,parts,selected):
        for i in range(parts['audience'].count()):
            item=parts['audience'].item(i)
            if not selected or not item.isHidden():
                item.setCheckState(Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)

    def apply_template(self,parts):
        tid=parts['template'].currentData()
        if tid=='__standard_invoice__' and parts['invoice']:
            parts['subject'].setText(INVOICE_SUBJECT)
            parts['body'].setPlainText(INVOICE_BODY)
            return
        t=next((t for t in self.template_records if t['id']==tid),None)
        if t:
            parts['subject'].setText(t['subject'])
            parts['body'].setPlainText(t['body'])

    def choose_root(self,parts):
        path=QFileDialog.getExistingDirectory(self,'Choose invoice PDF folder')
        if path:
            parts['root'].setText(path)

    def import_invoices(self,parts):
        path,_=QFileDialog.getOpenFileName(self,'Import invoice mapping','','Spreadsheets (*.xlsx *.csv)')
        if not path:
            return
        dialog=ImportDialog(path,'invoices',[],self)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            parts.pop('folder_entries',None)
            parts.pop('workspace_month',None)
            parts['rows']=dialog.records
            parts['root'].setReadOnly(False)
            parts['choose_root'].setEnabled(True)
            parts['folder_help'].setText('PDFPath in the mapping is relative to the folder selected above.')
            parts['manifest'].setText(f'{Path(path).name} · {len(dialog.records)} invoices · exact CustomerID matching')
            ids={r['CustomerID'] for r in parts['rows']}
            for i in range(parts['audience'].count()):
                item=parts['audience'].item(i)
                item.setCheckState(Qt.CheckState.Checked if item.data(Qt.ItemDataRole.UserRole) in ids else Qt.CheckState.Unchecked)

    def add_files(self,parts):
        paths,_=QFileDialog.getOpenFileNames(self,'Choose shared documents')
        existing={Path(parts['files'].item(i).data(Qt.ItemDataRole.UserRole)).resolve() for i in range(parts['files'].count())}
        for path in paths:
            key=Path(path).resolve()
            if key not in existing:
                item=QListWidgetItem(Path(path).name)
                item.setData(Qt.ItemDataRole.UserRole,path)
                item.setToolTip(path)
                parts['files'].addItem(item)
                existing.add(key)
        if parts['files'].count() and parts['files'].currentRow()<0:
            parts['files'].setCurrentRow(0)
        self.update_attachment_controls(parts)

    def remove_file(self,parts):
        parts['files'].takeItem(parts['files'].currentRow())
        self.update_attachment_controls(parts)

    def update_attachment_controls(self,parts):
        count=parts['files'].count()
        parts['attachment_count'].setText(f'{count} shared attachment'+('' if count==1 else 's') if count else 'No shared attachments selected')
        selected=parts['files'].currentRow()>=0
        parts['open_file'].setEnabled(selected)
        parts['remove_file'].setEnabled(selected)

    def open_source_attachment(self,parts):
        item=parts['files'].currentItem()
        if not item:
            raise ValueError('Select an attachment first.')
        path=Path(item.data(Qt.ItemDataRole.UserRole))
        if not path.is_file():
            raise ValueError('This attachment is no longer available. Choose the file again before preparing the review.')
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):
            raise ValueError('No application is available to open this attachment.')

    def prepare(self,parts):
        ids=[parts['audience'].item(i).data(Qt.ItemDataRole.UserRole) for i in range(parts['audience'].count()) if parts['audience'].item(i).checkState()==Qt.CheckState.Checked]
        if parts['invoice'] and not parts['rows']:
            raise ValueError('Import an invoice mapping before preparing this batch.')
        paths=[parts['files'].item(i).data(Qt.ItemDataRole.UserRole) for i in range(parts['files'].count())]
        if parts.get('folder_entries'):
            entries=[entry for entry in parts['folder_entries'] if entry['customer_id'] in ids]
            if set(ids)!={entry['customer_id'] for entry in entries}:
                raise ValueError('Every selected account needs a PDF from Invoices. Return there to choose the account’s invoices.')
            batch=self.svc.prepare_invoice_folder_batch(parts['root'].text(),entries,parts['subject'].text(),parts['body'].toPlainText(),month=parts['workspace_month'],shared_paths=paths,delivery_mode='live')
        else:
            batch=self.svc.prepare_batch(ids,parts['subject'].text(),parts['body'].toPlainText(),paths,parts['rows'] if parts['invoice'] else None,parts['root'].text() if parts['invoice'] else None,delivery_mode='live')
        self.refresh_batches()
        ReviewDialog(self,batch).exec()

    def build_batches(self):
        layout=self.page()
        layout.addWidget(note('Saved reviews, approved queues and scheduled batches. New invoice batches always need their own review.'))
        self.batch_table=table(['BatchID','Kind','Mode','Messages','Due (Europe/Dublin)','Status'])
        self.batch_table.itemDoubleClicked.connect(lambda _item:self.safe(self.review_selected))
        self.batch_table.itemSelectionChanged.connect(self.update_batch_cancel_action)
        layout.addWidget(self.batch_table,1)
        row=QHBoxLayout()
        row.addWidget(self.action('Refresh',self.refresh_batches))
        self.batch_cancel_button=self.action('Cancel remaining emails',self.cancel_selected,danger=True)
        self.batch_cancel_button.setEnabled(False)
        row.addWidget(self.batch_cancel_button)
        row.addStretch()
        row.addWidget(self.action('Process approved queue',self.run_queue))
        row.addWidget(self.action('Open batch review',self.review_selected,True))
        layout.addLayout(row)
        layout.addWidget(note('The registered Windows worker runs with this window closed while you are logged on. Keep the PC on, awake and connected. Overdue batches require fresh review.'))

    def refresh_batches(self):
        selected=self.selected_batch_id()
        self.batches=self.svc.batch_summaries()
        def local(value):
            return datetime.fromisoformat(value).astimezone(ZoneInfo('Europe/Dublin')).strftime('%d %b %Y %H:%M') if value else 'Awaiting approval'
        blocked=self.batch_table.blockSignals(True)
        try:
            self.batch_table.clearSelection()
            self.batch_table.setCurrentCell(-1,-1)
            fill(self.batch_table,[[b['id'],b['kind'],b['mode'],b['message_count'],local(b['due_at']),BATCH_NAMES.get(b['status'],b['status'])] for b in self.batches])
            for index,batch in enumerate(self.batches):
                self.batch_table.item(index,0).setData(Qt.ItemDataRole.UserRole,batch['id'])
                if batch['id']==selected:
                    self.batch_table.selectRow(index)
        finally:
            self.batch_table.blockSignals(blocked)
        self.update_batch_cancel_action()

    def selected_batch_id(self):
        rows=self.batch_table.selectionModel().selectedRows()
        row=rows[0].row() if len(rows)==1 else -1
        batches=getattr(self,'batches',[])
        item=self.batch_table.item(row,0) if row>=0 else None
        if row<0 or row>=len(batches) or not item or item.data(Qt.ItemDataRole.UserRole)!=batches[row]['id']:
            return None
        return batches[row]['id']

    def selected_batch(self):
        batch_id=self.selected_batch_id()
        if not batch_id:
            raise ValueError('Select a batch first.')
        return self.svc.get_batch(batch_id)

    def update_batch_cancel_action(self):
        batch_id=self.selected_batch_id()
        batch=next((b for b in getattr(self,'batches',[]) if b['id']==batch_id),None)
        self.batch_cancel_button.setEnabled(bool(batch and batch['pending_count']))

    def review_selected(self):
        ReviewDialog(self,self.selected_batch()).exec()

    def cancel_selected(self):
        self.cancel_pending_batch(self.selected_batch())

    def cancel_pending_batch(self,batch):
        waiting={m['id'] for m in batch['messages'] if m['state'] in ('review','queued','overdue')}
        if not waiting:
            self.refresh_batches()
            self.refresh_history(apply_filters=False)
            QMessageBox.information(self,'Nothing to cancel','This batch has no emails waiting to be sent. Emails already sent cannot be recalled.')
            return
        if not confirm_cancel(self,batch):
            return
        updated=self.svc.cancel_batch(batch['id'])
        cancelled=sum(m['id'] in waiting and m['state']=='cancelled' for m in updated['messages'])
        self.refresh_batches()
        self.refresh_history(apply_filters=False)
        label='email' if cancelled==1 else 'emails'
        detail=f"Batch: {batch['id']}\n{cancelled} waiting {label} cancelled."
        if not cancelled:
            detail+='\nNo waiting emails remained when cancellation was applied.'
        detail+='\n\nAn email already sending may finish. Emails already sent remain in history and cannot be recalled. Other batches continue.'
        QMessageBox.information(self,'Cancellation result',detail)

    def run_queue(self):
        if getattr(self,'queue_running',False):
            return
        self.queue_running=True
        def finished(result):
            self.refresh_batches()
            self.refresh_history(apply_filters=False)
            accepted='Accepted results (including saved simulations)' if result['mock_submitted'] else 'Accepted by outgoing server'
            detail=f"Sending attempts: {result['live_submitted']}\n{accepted}: {result['accepted']}\nSome recipients rejected: {result['partial']}\nFailed: {result['failed']}\nOutcome uncertain: {result['uncertain']}\nSent copies filed: {result['filed']}\nOverdue held: {result['overdue']}"
            if result['mock_submitted']:
                detail=f"Saved simulations (no email sent): {result['mock_submitted']}\n"+detail
            if result['locked']:
                detail+='\nAnother worker is already processing this queue.'
            QMessageBox.information(self,'Queue results',detail)
        self.start_task(lambda:run_once(self.store),finished)
        self.jobs[-1].is_queue=True

    def build_history(self):
        layout=self.page()
        self.history_offset=0
        self.history_page_size=50
        self.history_applied=None
        top=QHBoxLayout()
        self.history_search=QLineEdit()
        self.history_search.setPlaceholderText('Search customer, recipient, subject, Message-ID or result')
        self.history_search.returnPressed.connect(lambda:self.safe(self.refresh_history))
        top.addWidget(self.history_search,1)
        top.addWidget(self.action('Search / refresh',self.refresh_history))
        top.addWidget(self.action('Export filtered CSV',self.export_history))
        self.history_cancel_button=self.action('Cancel remaining emails',self.cancel_history_selected,danger=True)
        self.history_cancel_button.setEnabled(False)
        self.history_cancel_button.setToolTip('Cancel every waiting email in the selected email’s batch.')
        top.addWidget(self.history_cancel_button)
        layout.addLayout(top)
        filters=QHBoxLayout()
        filters.addWidget(QLabel('Show'))
        self.history_period=ManualComboBox()
        for label,value in [('This month','month'),('Today','today'),('Last month','last_month'),('This year','year'),('All history','all'),('Custom dates','custom')]:
            self.history_period.addItem(label,value)
        filters.addWidget(self.history_period)
        filters.addWidget(QLabel('From'))
        self.history_start=QLineEdit()
        filters.addWidget(self.history_start)
        filters.addWidget(QLabel('To'))
        self.history_end=QLineEdit()
        filters.addWidget(self.history_end)
        for field in (self.history_start,self.history_end):
            field.setPlaceholderText('YYYY-MM-DD')
            field.setMaximumWidth(140)
            field.setToolTip('Inclusive date in Irish local time, using the email’s last update. Format: YYYY-MM-DD.')
            field.returnPressed.connect(lambda:self.safe(self.refresh_history))
        self.history_apply=self.action('Apply filters',self.refresh_history)
        filters.addWidget(self.history_apply)
        filters.addStretch()
        layout.addLayout(filters)
        self.history_table=table(['Last updated (Irish time)','Mode','Customer','To','Subject','SMTP result','Sent copy'])
        self.history_table.itemSelectionChanged.connect(self.history_detail)
        layout.addWidget(self.history_table,2)
        paging=QHBoxLayout()
        self.history_summary=note('')
        paging.addWidget(self.history_summary,1)
        self.history_previous=self.action('Previous',self.previous_history_page)
        self.history_next=self.action('Next',self.next_history_page)
        paging.addWidget(self.history_previous)
        paging.addWidget(self.history_next)
        layout.addLayout(paging)
        self.history_text=QPlainTextEdit()
        self.history_text.setReadOnly(True)
        layout.addWidget(self.history_text,1)
        self.sent_repair_button=self.action('Save missing Sent copy',self.repair_selected_sent)
        self.sent_repair_button.setEnabled(False)
        layout.addWidget(self.sent_repair_button)
        layout.addWidget(note('Accepted means accepted by the outgoing server. It does not confirm inbox receipt or reading. Partial and uncertain results require administrator reconciliation.'))
        self.set_history_period(refresh=False)
        self.history_period.currentIndexChanged.connect(lambda _index:self.safe(self.set_history_period))

    def set_history_period(self,*args,refresh=True):
        today=datetime.now(ZoneInfo('Europe/Dublin')).date()
        period=self.history_period.currentData()
        first=today.replace(day=1)
        next_month=(first.replace(day=28)+timedelta(days=4)).replace(day=1)
        if period=='month':
            start,end=first,next_month-timedelta(days=1)
        elif period=='today':
            start=end=today
        elif period=='last_month':
            end=first-timedelta(days=1)
            start=end.replace(day=1)
        elif period=='year':
            start,end=today.replace(month=1,day=1),today.replace(month=12,day=31)
        elif period=='all':
            start=end=None
        else:
            start=end=None
            if not self.history_start.text() or not self.history_end.text():
                start,end=first,next_month-timedelta(days=1)
        if period!='custom' or start is not None:
            self.history_start.setText(start.isoformat() if start else '')
            self.history_end.setText(end.isoformat() if end else '')
        self.history_start.setEnabled(period=='custom')
        self.history_end.setEnabled(period=='custom')
        if refresh:
            self.refresh_history()

    def history_filter_values(self):
        start=self.history_start.text().strip() or None
        end=self.history_end.text().strip() or None
        if self.history_period.currentData()=='custom' and (not start or not end):
            raise ValueError('Enter both dates as YYYY-MM-DD, then apply the filters.')
        for value in (start,end):
            if value:
                try:
                    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):
                        raise ValueError()
                    date.fromisoformat(value)
                except ValueError:
                    raise ValueError('Enter valid history dates as YYYY-MM-DD.') from None
        if start and end and start>end:
            raise ValueError('The From date must be on or before the To date.')
        return {'search':self.history_search.text(),'start_date':start,'end_date':end}

    def next_history_page(self):
        self.history_offset+=self.history_page_size
        self.refresh_history(apply_filters=False)

    def previous_history_page(self):
        self.history_offset=max(0,self.history_offset-self.history_page_size)
        self.refresh_history(apply_filters=False)

    def refresh_history(self,*,apply_filters=True):
        today=datetime.now(ZoneInfo('Europe/Dublin')).date()
        applying=apply_filters or self.history_applied is None
        if applying:
            if self.history_period.currentData()!='custom':
                self.set_history_period(refresh=False)
            filters=self.history_filter_values()
        else:
            filters=self.history_applied
            period=self.history_period.currentData()
            if (period==getattr(self,'history_applied_period',None) and period not in ('custom','all')
                    and today!=getattr(self,'history_calendar_day',None)):
                self.set_history_period(refresh=False)
                filters=dict(filters,start_date=self.history_start.text(),end_date=self.history_end.text())
        offset=0 if filters!=self.history_applied else self.history_offset
        page=self.svc.history_page(**filters,limit=self.history_page_size,offset=offset)
        if offset and offset>=page['total']:
            offset=max(0,((page['total']-1)//self.history_page_size)*self.history_page_size)
            page=self.svc.history_page(**filters,limit=self.history_page_size,offset=offset)
        selected=self.selected_history_message()
        selected_id=selected['id'] if selected else None
        self.history_applied=dict(filters)
        if applying:
            self.history_applied_period=self.history_period.currentData()
        self.history_calendar_day=today
        self.history_offset=offset
        self.history=page['items']
        self.history_previous.setEnabled(offset>0)
        self.history_next.setEnabled(page['has_next'])
        self.history_summary.setText(f"Showing {offset+1}–{offset+len(self.history)} of {page['total']} emails · Newest updates first" if self.history else 'No emails match these filters. Choose All history to look further back.')
        def local(value):
            return datetime.fromisoformat(value).astimezone(ZoneInfo('Europe/Dublin')).strftime('%d %b %Y %H:%M')
        blocked=self.history_table.blockSignals(True)
        try:
            self.history_table.clearSelection()
            self.history_table.setCurrentCell(-1,-1)
            fill(self.history_table,[[local(m['updated_at']),m['mode'],m['customer_name'],joined(m['to']),m['subject'],message_state(m,m['mode']),SENT_NAMES.get(m['sent_state'],m['sent_state'])] for m in self.history])
            for index,message in enumerate(self.history):
                self.history_table.item(index,0).setData(Qt.ItemDataRole.UserRole,message['id'])
                if message['id']==selected_id:
                    self.history_table.selectRow(index)
        finally:
            self.history_table.blockSignals(blocked)
        self.history_detail()

    def selected_history_message(self):
        rows=self.history_table.selectionModel().selectedRows()
        row=rows[0].row() if len(rows)==1 else -1
        history=getattr(self,'history',[])
        item=self.history_table.item(row,0) if row>=0 else None
        if row<0 or row>=len(history) or not item or item.data(Qt.ItemDataRole.UserRole)!=history[row]['id']:
            return None
        return history[row]

    def history_detail(self):
        message=self.selected_history_message()
        self.history_text.setPlainText(json.dumps(message,indent=2,ensure_ascii=False) if message else '')
        self.update_sent_repair_action()
        batch=self.svc.get_batch(message['batch_id']) if message else None
        self.history_cancel_button.setEnabled(bool(batch and any(m['state'] in ('review','queued','overdue') for m in batch['messages'])))

    def cancel_history_selected(self):
        message=self.selected_history_message()
        if not message:
            raise ValueError('Select an email from the batch you want to cancel.')
        self.cancel_pending_batch(self.svc.get_batch(message['batch_id']))

    def update_sent_repair_action(self):
        message=self.selected_history_message()
        eligible=bool(message and message['mode']!='mock' and message['state'] in ('accepted','partial') and message['sent_state'] in ('pending','uncertain'))
        self.sent_repair_button.setEnabled(eligible and not getattr(self,'sent_repair_running',False))
        self.sent_repair_button.setText('Check uncertain Sent copy' if eligible and message['sent_state']=='uncertain' else 'Save missing Sent copy')

    def repair_selected_sent(self):
        if getattr(self,'sent_repair_running',False):
            return
        message=self.selected_history_message()
        if not message:
            raise ValueError('Select a delivered message with a missing Sent copy.')
        if message['mode']=='mock' or message['state'] not in ('accepted','partial') or message['sent_state'] not in ('pending','uncertain'):
            raise ValueError('Select a real delivered message whose Sent copy is pending or uncertain.')
        cfg=self.svc.get_batch(message['batch_id'])['config']
        detail=f"Save or check the Sent copy for this delivered message?\n\nMailbox: {cfg['username']}\nFolder: {cfg['sent_folder']}\nCustomer: {message['customer_name']}\nSubject: {message['subject']}\n\nThe original saved message is used. No email will be sent again."
        if message['sent_state']=='uncertain':
            detail+='\nThe earlier filing outcome is unknown, so this action will search only.'
        if not confirm(self,'Save missing Sent copy',detail):
            return
        self.sent_repair_running=True
        self.update_sent_repair_action()
        def result(report):
            self.refresh_history(apply_filters=False)
            self.refresh_batches()
            if report['locked']:
                QMessageBox.information(self,'Work in progress','Another worker is active. Wait for it to finish, then check the Sent copy again.')
            else:
                QMessageBox.information(self,'Sent copy result',f"Copies filed: {report['filed']}\nAlready filed: {report['already_filed']}\nStill pending: {report['filing_pending']}\nFiling uncertain: {report['filing_uncertain']}\n\nNo emails were sent again.")
        self.start_task(lambda:repair_sent_copies(self.store,[message['id']]),result,on_finished=self.sent_repair_finished)

    def sent_repair_finished(self):
        self.sent_repair_running=False
        self.update_sent_repair_action()

    def export_history(self):
        path,_=QFileDialog.getSaveFileName(self,'Export sending history','CEB sending history.csv','CSV (*.csv)')
        if path:
            self.svc.export_history(path,**self.history_applied)
            QMessageBox.information(self,'Export complete','Saved all results matching the applied filters, including other pages, to '+path)

    def build_settings(self):
        layout=self.page()
        scroll=QScrollArea()
        self.settings_scroll=scroll
        scroll.setObjectName('settingsScroll')
        scroll.setWidgetResizable(True)
        scroll.viewport().setObjectName('settingsViewport')
        scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        content=QWidget()
        content.setObjectName('settingsContent')
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        form=QFormLayout(content)
        form.setContentsMargins(18,18,18,18)
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(12)
        self.settings_widgets={}
        labels=[('username','Authentication username'),('from_address','From address'),('reply_to','Reply-To (optional)'),('display_name','Sender display name'),('smtp_host','SMTP host — verified implicit TLS'),('smtp_port','SMTP port'),('imap_host','IMAP host — verified implicit TLS'),('imap_port','IMAP port')]
        for key,label in labels:
            widget=IntegerField() if key.endswith('_port') else QLineEdit()
            if isinstance(widget,QSpinBox):
                widget.setRange(1,65535)
            self.settings_widgets[key]=widget
            form.addRow(label,widget)
        self.password=QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText('Leave blank to keep stored password')
        form.addRow('Password — native credential store',self.password)
        self.sender_permission=QCheckBox()
        form.addRow(self.sender_permission)
        form.addRow(note('Use your mailbox address as From. For a different alias, first confirm with your provider that this account may send as that address.'))
        sent=ManualComboBox()
        sent.setEditable(True)
        self.settings_widgets['sent_folder']=sent
        form.addRow('Existing server Sent folder',sent)
        for key in ('username','from_address','smtp_host','smtp_port','imap_host','imap_port'):
            widget=self.settings_widgets[key]
            signal=widget.valueChanged if isinstance(widget,QSpinBox) else widget.textChanged
            signal.connect(lambda _value,field=key:self.sender_identity_changed(field))
        policy=ManualComboBox()
        policy.addItem('Save a copy in my mailbox’s Sent folder','append')
        policy.addItem('Don’t save a copy in my mailbox','none')
        self.settings_widgets['sent_policy']=policy
        policy.currentIndexChanged.connect(self.update_sent_copy_fields)
        form.addRow('Mailbox Sent copies',policy)
        form.addRow(note('Sending history records the result either way. The Sent folder above is used only when saving a mailbox copy. Save settings to apply this choice to new reviews. Your email provider may also save its own copy.'))
        self.test_connection_button=self.action('Test connection and find Sent folder',self.test_account)
        form.addRow(self.test_connection_button)
        self.connection_progress=QProgressBar()
        self.connection_progress.setObjectName('connectionProgress')
        self.connection_progress.setRange(0,0)
        self.connection_progress.setTextVisible(False)
        self.connection_progress.setFixedHeight(7)
        self.connection_progress.hide()
        form.addRow(self.connection_progress)
        self.connection_result=QPlainTextEdit()
        self.connection_result.setReadOnly(True)
        self.connection_result.setMinimumHeight(100)
        self.connection_result.setMaximumHeight(150)
        self.connection_result.setPlainText('For first setup, test the mailbox and Save settings. Choose its Sent folder if you want mailbox copies. Saved details and the selected folder are remembered when you reopen the app. Test again after changing the account, servers or password, or if a connection fails. No email is sent. An entered password is temporary until you Save settings; leave it blank to use the saved password.')
        form.addRow(self.connection_result)
        for key,label in [('signature','Business signature')]:
            widget=QPlainTextEdit()
            widget.setMaximumHeight(100)
            self.settings_widgets[key]=widget
            form.addRow(label,widget)
        for key,label,minimum,maximum in [('rate_seconds','Minimum seconds between submissions',0,3600),('max_recipients','Total To + Cc + Bcc per email',1,10000),('max_attachment_mb','Maximum total attachment MB per email',0.1,250),('overdue_minutes','Hold if overdue by this many minutes',1,10080)]:
            widget=IntegerField() if key in ('max_recipients','overdue_minutes') else DecimalField()
            widget.setRange(minimum,maximum)
            self.settings_widgets[key]=widget
            form.addRow(label,widget)
        form.addRow(note('Defaults are application limits; confirm provider limits before live sending. Changes affect new reviews. Cancel and prepare again to change a queued batch.'))
        form.addRow(note('Windows scheduling: run scripts/register-worker.ps1 under this Windows user. The PC must be on, awake, connected and logged on. The main window can be closed.'))
        form.addRow(self.action('Open administrator guide',self.open_guide))
        form.addRow(note('Local data folder: '+str(self.store.root)))
        scroll.setWidget(content)
        layout.addWidget(scroll,1)
        self.save_settings_button=self.action('Save settings',self.save_settings,True)
        layout.addWidget(self.save_settings_button)

    def load_settings(self):
        cfg=self.svc.settings()
        for key,widget in self.settings_widgets.items():
            widget.blockSignals(True)
            value=cfg[key]
            if key=='sent_policy' and value=='provider':
                # Present the new no-copy choice without rewriting saved preferences
                # or historical reviews. Save settings applies it to future reviews.
                value='none'
            if isinstance(widget,QLineEdit):
                widget.setText(str(value))
            elif isinstance(widget,QPlainTextEdit):
                widget.setPlainText(joined(value) if isinstance(value,list) else value)
            elif isinstance(widget,(QSpinBox,QDoubleSpinBox)):
                widget.setValue(value)
            elif widget.isEditable():
                widget.setCurrentText(value)
            else:
                widget.setCurrentIndex(widget.findData(value))
            widget.blockSignals(False)
        self.sender_identity_changed()
        self.sender_permission.setChecked(cfg['from_address'].lower() in cfg['authorised_from'])
        self.update_sent_copy_fields()

    def update_sent_copy_fields(self,*args):
        enabled=self.settings_widgets['sent_policy'].currentData()=='append'
        folder=self.settings_widgets['sent_folder']
        folder.setEnabled(enabled)
        folder.setToolTip('The existing mailbox folder where sent copies will be saved.' if enabled else 'Not required when mailbox copies are turned off. Your previous selection is kept.')
        if hasattr(self,'test_connection_button') and not getattr(self,'connection_test_running',False):
            self.test_connection_button.setText('Test connection and find Sent folder' if enabled else 'Test email connection')

    def sender_identity_changed(self,field=None):
        sender=self.settings_widgets['from_address'].text().strip()
        username=self.settings_widgets['username'].text().strip()
        self.sender_permission.setChecked(False)
        self.sender_permission.setText(f'I have confirmed this account is authorised to send as {sender}.')
        self.sender_permission.setVisible(bool(sender) and sender.casefold()!=username.casefold())
        if field in ('username','smtp_host','smtp_port','imap_host','imap_port'):
            self.settings_widgets['sent_folder'].clear()
            self.settings_widgets['sent_folder'].clearEditText()

    def collect_settings(self):
        cfg=self.svc.settings()
        for key,widget in self.settings_widgets.items():
            if isinstance(widget,QLineEdit):
                value=widget.text().strip()
            elif isinstance(widget,QPlainTextEdit):
                value=widget.toPlainText()
            elif isinstance(widget,(QSpinBox,QDoubleSpinBox)):
                value=widget.value()
            else:
                value=widget.currentText() if widget.isEditable() else widget.currentData()
            cfg[key]=value
        mailbox=cfg['username'].lower()
        authorised=[mailbox] if valid_address(mailbox) else []
        if self.sender_permission.isChecked() and cfg['from_address'].lower() not in authorised:
            authorised.append(cfg['from_address'].lower())
        cfg['authorised_from']=authorised
        return cfg

    def save_settings(self):
        cfg=self.collect_settings()
        self.svc.save_settings(cfg,confirm_sender=self.sender_permission.isVisible() and self.sender_permission.isChecked())
        password=self.password.text()
        def saved(_result):
            self.password.clear()
            self.refresh_status()
            QMessageBox.information(self,'Settings saved','Settings saved. Approved batches retain the configuration reviewed with them.')
        if password:
            self.start_task(lambda:save_password(cfg,password),saved)
        else:
            saved(None)

    def test_account(self):
        if getattr(self,'connection_test_running',False):
            return
        cfg=self.collect_settings()
        if not cfg['username'] or not cfg['smtp_host']:
            raise ValueError('Enter the mailbox username and SMTP server before testing.')
        if cfg['sent_policy']!='none' and not cfg['imap_host']:
            raise ValueError('Enter the IMAP server to test the connection and find the Sent folder.')
        # Connection testing authenticates only; it never submits a message.
        cfg['mode']='live_test'
        password=self.password.text()
        self.connection_test_running=True
        self.test_connection_button.setText('Testing connections…')
        self.test_connection_button.setEnabled(False)
        self.save_settings_button.setEnabled(False)
        self.connection_progress.show()
        self.connection_result.setPlainText(f"Testing mailbox: {cfg['username']}\nNo email will be sent.\n")
        QTimer.singleShot(0,self.reveal_connection_result)
        self.connection_test_elapsed=0
        self.connection_test_timer=QTimer(self)
        self.connection_test_timer.setInterval(1000)
        self.connection_test_timer.timeout.connect(self.connection_test_tick)
        self.connection_test_timer.start()
        def work(report):
            return test_connections(cfg,progress=report,password=password or None)
        def result(data):
            same_account=all(self.collect_settings()[key]==cfg[key] for key in ('username','smtp_host','smtp_port','imap_host','imap_port'))
            imap_status='IMAP: Not needed — mailbox copies are off' if data.get('imap_skipped') else f"IMAP login/folders: {'OK' if data.get('imap') else 'FAILED'}"
            summary=(f"Mailbox: {cfg['username']}\nSMTP login: {'OK' if data.get('smtp') else 'FAILED'}\n{imap_status}\n\n"+data['detail']+'\n\nNo email was sent.')
            if same_account and data.get('imap'):
                combo=self.settings_widgets['sent_folder']
                selected=combo.currentText()
                combo.clear()
                combo.clearEditText()
                combo.addItems(data['folders'])
                combo.setCurrentText(selected)
                summary+='\nSelect the existing Sent folder from the list, then Save settings. It will be remembered next time you open the app.'
            elif same_account and data.get('imap_skipped') and data.get('ok'):
                summary+='\nSave settings to remember the connection details. No Sent folder is needed while mailbox copies are turned off.'
            elif not same_account:
                summary+='\nAccount fields changed during the test. Test the current account again before selecting its Sent folder.'
            self.connection_result.setPlainText(summary)
            QTimer.singleShot(0,self.reveal_connection_result)
            if data.get('ok'):
                QMessageBox.information(self,'Connection test succeeded',summary)
            else:
                QMessageBox.warning(self,'Connection test needs attention',summary)
        self.start_task(work,result,on_error=self.connection_test_failed,on_progress=self.connection_test_progress,on_finished=self.connection_test_finished)

    def reveal_connection_result(self):
        # QPlainTextEdit reports its caret to ensureWidgetVisible, which can hide the rest of the panel.
        bottom=self.connection_result.y()+self.connection_result.height()+20
        self.settings_scroll.verticalScrollBar().setValue(max(0,bottom-self.settings_scroll.viewport().height()))

    def connection_test_progress(self,stage):
        self.connection_result.appendPlainText(stage)
        self.connection_result.ensureCursorVisible()
        self.statusBar().showMessage(stage)

    def connection_test_tick(self):
        self.connection_test_elapsed+=1
        self.test_connection_button.setText(f'Testing connections… {self.connection_test_elapsed}s')
        if self.connection_test_elapsed==15:
            self.connection_result.appendPlainText('Still waiting. Check for a desktop wallet permission or unlock window; server connection attempts also have time limits.')

    def connection_test_failed(self,error):
        detail='Connection test could not finish:\n'+error+'\n\nCheck the account password and approve any desktop wallet prompt. No email was sent.'
        self.connection_result.setPlainText(detail)
        QMessageBox.warning(self,'Connection test failed',detail)

    def connection_test_finished(self):
        self.connection_test_timer.stop()
        self.connection_test_timer.deleteLater()
        self.connection_progress.hide()
        self.test_connection_button.setEnabled(True)
        self.save_settings_button.setEnabled(True)
        self.connection_test_running=False
        self.update_sent_copy_fields()

    def open_guide(self):
        root=Path(sys.executable).parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent.parent
        path=root/'docs'/'ADMIN.md'
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            raise ValueError('Open docs/ADMIN.md in the application folder.')

    def refresh_status(self):
        cfg=self.svc.settings()
        self.mode_banner.setText('Sender: '+cfg['from_address']+'     |     Emails are sent only after review and approval')
        for parts in self.composers.values():
            parts['sender'].setText('From: '+cfg['from_address']+'  ·  Signature added at review')
        if self.names[self.stack.currentIndex()]=='Scheduled batches':
            self.refresh_batches()
        elif self.names[self.stack.currentIndex()]=='Sending history':
            self.refresh_history(apply_filters=False)

    def refresh(self):
        self.refresh_customers()
        self.refresh_templates()
        self.load_settings()
        self.refresh_batches()
        self.refresh_history(apply_filters=False)
        self.refresh_status()
