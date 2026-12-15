import hashlib
import json
from datetime import datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest
from pypdf import PdfWriter

from ceb_emailer.service import Service, dublin_time
from ceb_emailer.storage import Store


@pytest.fixture
def app(tmp_path):
    service = Service(Store(tmp_path / 'data'))
    service.seed_demo()
    return service


@pytest.fixture
def invoices(tmp_path):
    root = tmp_path / 'Dropbox'
    root.mkdir()
    for number in ('1001','1002','1003'):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({'/Title': 'FICTIONAL TEST ' + number})
        writer.write(root / (number + '.pdf'))
    return root


def mapping(cid, number):
    return {'CustomerID': cid, 'InvoiceNumber': number, 'PDFPath': number + '.pdf'}


def test_customer_grouping_and_exact_attachments(app, invoices):
    rows = [mapping('DEMO-001','1001'),mapping('DEMO-001','1002'),mapping('DEMO-002','1003')]
    batch = app.prepare_batch(['DEMO-001','DEMO-002'],'Invoices {invoice_numbers}','Hello {customer_name}',invoice_rows=rows,invoice_root=invoices)
    assert len(batch['messages']) == 2
    first, second = batch['messages']
    assert first['invoice_numbers'] == ['1001','1002']
    assert len(first['attachments']) == 2
    assert first['cc'] == ['books@example.com','accounts@example.com']
    assert second['cc'] == ['books@example.com']
    assert len(second['attachments']) == 1
    assert first['to'] != second['to']
    assert app.attachment_path(first['id'],0).read_bytes() == (invoices/'1001.pdf').read_bytes()


def test_single_pdf(app,invoices):
    batch=app.prepare_batch(['DEMO-003'],'Invoice','Hello',invoice_rows=[mapping('DEMO-003','1001')],invoice_root=invoices)
    assert len(batch['messages'])==1
    assert len(batch['messages'][0]['attachments'])==1


def test_source_changes_do_not_change_snapshot(app, invoices):
    batch = app.prepare_batch(['DEMO-001'],'Invoice','Hello {customer_name}',invoice_rows=[mapping('DEMO-001','1001')],invoice_root=invoices)
    original=(invoices/'1001.pdf').read_bytes()
    (invoices/'1001.pdf').write_bytes(b'changed source')
    customer=app.customers()[0]
    customer['to']=['replacement@example.com']
    app.save_customer(customer)
    app.approve_batch(batch['id'],batch['review_digest'])
    restored=Service(Store(app.store.root)).get_batch(batch['id'])
    assert restored['messages'][0]['to']==['harbour@example.com']
    assert app.attachment_path(batch['messages'][0]['id'],0).read_bytes()==original


def test_deleting_customer_and_template_preserves_reviews_queue_and_history(app,invoices):
    from ceb_emailer.delivery import run_once
    app.save_settings({'rate_seconds':0})
    template=app.templates()[0]
    sent=app.prepare_batch(['DEMO-001'],template['subject'],template['body'],shared_paths=[invoices/'1001.pdf'])
    app.approve_batch(sent['id'],sent['review_digest'])
    assert run_once(app.store)['mock_submitted']==1
    review=app.prepare_batch(['DEMO-001'],'Review','Saved draft',shared_paths=[invoices/'1002.pdf'])
    queued=app.prepare_batch(['DEMO-001'],'Queue','Saved queue')
    app.approve_batch(queued['id'],queued['review_digest'])
    snapshots={b['id']:app.get_batch(b['id']) for b in (sent,review,queued)}
    history=app.history()
    with app.store.connect() as db:
        messages=[tuple(row) for row in db.execute('SELECT * FROM messages ORDER BY id')]
        approvals=[tuple(row) for row in db.execute('SELECT * FROM approvals ORDER BY id')]
    app.delete_customer('DEMO-001')
    app.delete_template(template['id'])
    reopened=Service(Store(app.store.root))
    assert {c['id'] for c in reopened.customers()}=={'DEMO-002','DEMO-003'}
    assert template['id'] not in {t['id'] for t in reopened.templates()}
    assert reopened.history()==history
    for batch_id,before in snapshots.items():
        assert reopened.get_batch(batch_id)==before
    with reopened.store.connect() as db:
        assert [tuple(row) for row in db.execute('SELECT * FROM messages ORDER BY id')]==messages
        assert [tuple(row) for row in db.execute('SELECT * FROM approvals ORDER BY id')]==approvals
    assert reopened.attachment_path(sent['messages'][0]['id'],0).read_bytes()==(invoices/'1001.pdf').read_bytes()
    with pytest.raises(ValueError,match='missing or inactive'):
        reopened.prepare_batch(['DEMO-001'],'New','Must choose an existing customer')
    reopened.approve_batch(review['id'],review['review_digest'])
    assert run_once(reopened.store)['mock_submitted']==2
    assert len(reopened.history())==3


@pytest.mark.parametrize('kind',['customer','template'])
def test_deleting_missing_record_does_not_remove_other_records(app,kind):
    customers,templates=app.customers(),app.templates()
    with pytest.raises(ValueError,match='no longer exists'):
        getattr(app,'delete_'+kind)('missing-id')
    assert app.customers()==customers and app.templates()==templates


def test_customer_account_details_persist_and_unmapped_updates_preserve_values(app):
    customer=app.customers()[0]
    saved=app.save_customer(dict(customer,address1='First Street',address2='Town',address3='County',contact='Alex',second_email='BACKUP@EXAMPLE.COM'))
    assert saved['second_email']==['backup@example.com']
    updated=app.save_customer({'id':customer['id'],'name':'Renamed venue','to':customer['to']})
    assert [updated[k] for k in ('address1','address2','address3','contact')]==['First Street','Town','County','Alex']
    assert updated['second_email']==['backup@example.com']
    assert updated['cc']==customer['cc'] and updated['bcc']==customer['bcc']
    assert Service(Store(app.store.root)).customers()[0]==updated
    cleared=app.save_customer(dict(updated,address1='',contact='',second_email=''))
    assert cleared['address1']==cleared['contact']=='' and cleared['second_email']==[]


def test_import_preview_validates_retained_recipients_without_writing(app):
    before=app.customers()
    imported={'id':'DEMO-001','name':'Updated venue','to':['books@example.com']}
    with pytest.raises(ValueError,match='more than once'):
        app.validate_customer(imported)
    effective,issues=app.preview_customers([imported,{'id':'DEMO-003','name':'Other venue','to':['new@example.com']}])
    assert len(effective)==1 and len(issues)==1
    assert issues[0].startswith('A/C DEMO-001:') and 'more than once' in issues[0]
    assert app.customers()==before


def test_contact_import_is_atomic_when_later_row_conflicts_with_retained_cc(app):
    before=app.customers()
    rows=[{'id':'NEW-001','name':'New venue','to':['new@example.com']},
          {'id':'DEMO-001','name':'Changed venue','to':['books@example.com']}]
    with pytest.raises(ValueError,match='A/C DEMO-001.*more than once'):
        app.import_customers(rows)
    assert app.customers()==before
    assert app.store.get_customer('NEW-001') is None
    rows[1]['to']=['replacement@example.com']
    saved=app.import_customers(rows)
    assert len(saved)==2
    assert saved[1]['cc']==before[0]['cc']
    assert app.store.get_customer('NEW-001')['to']==['new@example.com']


def test_contact_import_duplicate_accounts_do_not_write_partial_results(app):
    before=app.customers()
    row={'id':'NEW-001','name':'New venue','to':['new@example.com']}
    with pytest.raises(ValueError,match='more than once'):
        app.import_customers([row,row])
    assert app.customers()==before


def test_legacy_contacts_gain_empty_fields_without_rewriting_database(app):
    customer=app.customers()[0]
    legacy={key:value for key,value in customer.items() if key not in ('address1','address2','address3','contact','second_email')}
    legacy.update(dropbox_url='https://www.dropbox.com/old-link',invoice_folder='/old/folder')
    raw=json.dumps(legacy)
    with app.store.connect() as db:
        db.execute('UPDATE customers SET data=? WHERE id=?',(raw,customer['id']))
    loaded=app.customers()[0]
    assert [loaded[k] for k in ('address1','address2','address3','contact')]==['','','','']
    assert loaded['second_email']==[]
    assert 'dropbox_url' not in loaded and 'invoice_folder' not in loaded
    with app.store.connect() as db:
        assert db.execute('SELECT data FROM customers WHERE id=?',(customer['id'],)).fetchone()['data']==raw
    saved=app.save_customer(loaded)
    assert 'dropbox_url' not in saved and 'invoice_folder' not in saved


@pytest.mark.parametrize('value',['not-an-email','first@example.com\r\nBcc: other@example.com'])
def test_invalid_secondary_email_is_rejected(app,value):
    with pytest.raises(ValueError,match='Second Email'):
        app.save_customer(dict(app.customers()[0],second_email=value))


def test_second_email_is_stored_only_and_never_used_for_sending(app):
    customer=app.customers()[2]
    saved=app.save_customer(dict(customer,second_email=['BACKUP@EXAMPLE.COM',customer['to'][0].upper()]))
    assert saved['second_email']==['backup@example.com',customer['to'][0]]
    app.save_settings({'mode':'live_test','sent_folder':'Sent','allowlist':customer['to'],'max_recipients':1})
    batch=app.prepare_batch([customer['id']],'Subject','Body',dummy=True)
    message=batch['messages'][0]
    assert message['to']==customer['to'] and message['cc']==[] and message['bcc']==[]
    with app.store.connect() as db:
        raw=db.execute('SELECT raw FROM messages WHERE id=?',(message['id'],)).fetchone()['raw']
    assert b'backup@example.com' not in raw
    app.approve_batch(batch['id'],batch['review_digest'])
    # The frozen configuration and envelope validate without the stored-only address.
    from ceb_emailer.delivery import _load, _validate
    assert _validate(_load(app.store,message['id']))[-1]==customer['to']


def test_old_customer_folder_manifest_stays_valid_after_feature_removal(app,invoices):
    from ceb_emailer.service import digest
    from ceb_emailer.delivery import run_once
    batch=app.prepare_batch(['DEMO-003'],'Invoice','Hello',invoice_rows=[mapping('DEMO-003','1001')],invoice_root=invoices)
    with app.store.connect() as db:
        manifest=json.loads(db.execute('SELECT data FROM batches WHERE id=?',(batch['id'],)).fetchone()['data'])
        manifest['invoice_source']='customer_folders'
        manifest.pop('review_digest')
        manifest['review_digest']=digest(manifest)
        db.execute('UPDATE batches SET data=? WHERE id=?',(json.dumps(manifest),batch['id']))
        original_raw=db.execute('SELECT raw FROM messages WHERE batch_id=?',(batch['id'],)).fetchone()['raw']
    restored=Service(Store(app.store.root)).get_batch(batch['id'])
    assert restored['invoice_source']=='customer_folders'
    app.approve_batch(restored['id'],restored['review_digest'])
    assert run_once(app.store)['mock_submitted']==1
    assert app.attachment_path(restored['messages'][0]['id'],0).read_bytes()==(invoices/'1001.pdf').read_bytes()
    with app.store.connect() as db:
        assert db.execute('SELECT raw FROM messages WHERE batch_id=?',(batch['id'],)).fetchone()['raw']==original_raw


@pytest.mark.parametrize('bad', ['not-an-address','x@example.com\r\nBcc: other@example.com','a..b@example.com'])
def test_invalid_customer_address_blocked(app,bad):
    with pytest.raises(ValueError):
        app.save_customer(dict(id='BAD',name='Bad customer',to=[bad],cc=[],bcc=[]))


def test_recipient_roles_conflict(app):
    with pytest.raises(ValueError,match='more than once'):
        app.save_customer(dict(id='BAD',name='Bad customer',to=['a@example.com'],cc=['a@example.com']))


@pytest.mark.parametrize('row,match', [
    ({'CustomerID':'UNKNOWN','InvoiceNumber':'1','PDFPath':'1001.pdf'},'no saved customer'),
    ({'CustomerID':'DEMO-001','InvoiceNumber':'1','PDFPath':'missing.pdf'},'Cannot read'),
    ({'CustomerID':'DEMO-001','InvoiceNumber':'1','PDFPath':'../escape.pdf'},'inside'),
])
def test_invalid_mappings_block(app,invoices,row,match):
    with pytest.raises(ValueError,match=match):
        app.prepare_batch(['DEMO-001'],'Invoice','Hello',invoice_rows=[row],invoice_root=invoices)
    assert app.list_batches()==[]


def test_duplicate_invoices_and_unreadable_pdf(app,invoices):
    row=mapping('DEMO-001','1001')
    with pytest.raises(ValueError,match='Duplicate'):
        app.prepare_batch(['DEMO-001'],'Invoice','Hello',invoice_rows=[row,row],invoice_root=invoices)
    (invoices/'1001.pdf').write_bytes(b'not a PDF')
    with pytest.raises(ValueError,match='readable'):
        app.prepare_batch(['DEMO-001'],'Invoice','Hello',invoice_rows=[row],invoice_root=invoices)


def test_review_tampering_blocks_approval(app):
    batch=app.prepare_batch(['DEMO-001'],'Subject','Body')
    with app.store.connect() as db:
        db.execute('UPDATE messages SET raw=? WHERE batch_id=?',(b'tampered',batch['id']))
    with pytest.raises(ValueError,match='changed'):
        app.approve_batch(batch['id'],batch['review_digest'])


def test_double_approval_and_restart(app):
    batch=app.prepare_batch(['DEMO-001'],'Subject','Body')
    app.approve_batch(batch['id'],batch['review_digest'])
    with pytest.raises(ValueError,match='already'):
        Service(Store(app.store.root)).approve_batch(batch['id'],batch['review_digest'])


def test_allowlist_includes_both_bookkeepers_and_bcc(app):
    app.save_settings({'mode':'live_test','sent_folder':'Sent','allowlist':['harbour@example.com','books@example.com']})
    with pytest.raises(ValueError,match='allowlist'):
        app.prepare_batch(['DEMO-001'],'Subject','Body',dummy=True)
    with pytest.raises(ValueError,match='dummy'):
        app.prepare_batch(['DEMO-001'],'Subject','Body')
    app.save_settings({'allowlist':['harbour@example.com','books@example.com','accounts@example.com']})
    assert app.prepare_batch(['DEMO-001'],'Subject','Body',dummy=True)['dummy']


def test_unauthorised_from(app):
    with pytest.raises(ValueError,match='authorised'):
        app.save_settings({'from_address':'info@ceb.ie'})


def test_bcc_only_envelope_and_not_rfc_header(app):
    c=app.customers()[0]
    c['bcc']=['audit@example.com']
    app.save_customer(c)
    batch=app.prepare_batch(['DEMO-001'],'Subject','Body')
    with app.store.connect() as db:
        row=db.execute('SELECT raw FROM messages').fetchone()
    message=BytesParser(policy=policy.default).parsebytes(row['raw'])
    assert message['Bcc'] is None
    assert batch['messages'][0]['bcc']==['audit@example.com']


def test_dst_times_rejected():
    with pytest.raises(ValueError,match='does not exist'):
        dublin_time('2026-03-29 01:30')
    with pytest.raises(ValueError,match='occurs twice'):
        dublin_time('2026-10-25 01:30')
    assert dublin_time('2026-07-01 10:00').hour==9
    assert dublin_time('2026-12-01 10:00').hour==10


def test_recipient_count_includes_copies(app):
    app.save_settings({'max_recipients':2})
    with pytest.raises(ValueError,match='recipient limit'):
        app.prepare_batch(['DEMO-001'],'Subject','Body')


def test_history_export(app,tmp_path):
    batch=app.prepare_batch(['DEMO-001'],'=unsafe spreadsheet formula','Hello')
    path=tmp_path/'history.csv'
    app.export_history(path)
    text=path.read_text(encoding='utf-8-sig')
    assert "'=unsafe" in text
    assert batch['id'] in text
    assert len(app.history('harbour'))==1


def test_own_mailbox_can_replace_ceb_account_and_drops_old_permissions(app):
    app.save_settings({'from_address':'info@ceb.ie'},confirm_sender=True)
    old=app.prepare_batch(['DEMO-003'],'Existing reviewed message','Body')
    cfg=app.save_settings({'username':'owner@example.net','from_address':'owner@example.net'})
    assert cfg['authorised_from']==['owner@example.net']
    assert cfg['from_address']=='owner@example.net'
    assert app.get_batch(old['id'])['config']['from_address']=='info@ceb.ie'
    assert app.get_batch(old['id'])['messages'][0]['from_address']=='info@ceb.ie'


def test_alias_permission_cannot_be_granted_by_copying_a_settings_list(app):
    with pytest.raises(ValueError,match='authorised'):
        app.save_settings({'from_address':'info@ceb.ie','authorised_from':['abass@ceb.ie','info@ceb.ie']})
    cfg=app.save_settings({'from_address':'info@ceb.ie'},confirm_sender=True)
    assert 'info@ceb.ie' in cfg['authorised_from']
    copied=dict(cfg,username='owner@example.net')
    with pytest.raises(ValueError,match='authorised'):
        app.save_settings(copied)


@pytest.mark.parametrize('change',[{'smtp_host':'other.example.net'},{'smtp_port':1465},{'username':'another@example.net'}])
def test_alias_permission_is_bound_to_smtp_account(app,change):
    app.save_settings({'from_address':'info@ceb.ie'},confirm_sender=True)
    with pytest.raises(ValueError,match='authorised'):
        app.save_settings(change)
    assert app.settings()['from_address']=='info@ceb.ie'
    cfg=app.save_settings(change,confirm_sender=True)
    assert 'info@ceb.ie' in cfg['authorised_from']
