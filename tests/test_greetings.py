from email import policy
from email.parser import BytesParser

import pytest
from pypdf import PdfWriter

from ceb_emailer.service import Service
from ceb_emailer.storage import Store
from ceb_emailer.ui import INVOICE_BODY, INVOICE_SUBJECT


@pytest.mark.parametrize(('extra', 'expected'), [
    ({'contact': '  Daniel  '}, 'Daniel'),
    ({'contact': ''}, 'Fictional Venue'),
    ({'contact': ' \t '}, 'Fictional Venue'),
    ({}, 'Fictional Venue'),
    ({'contact': None}, 'Fictional Venue'),
    ({'contact': 'Gráinne Ó Briain'}, 'Gráinne Ó Briain'),
    ({'contact': '{customer_name}'}, '{customer_name}'),
])
def test_greeting_contact_and_company_placeholders(extra, expected):
    customer = dict(id='TEST-001', name='Fictional Venue', **extra)
    assert Service._personalise(
        '{greeting_name} | {customer_name} | {CustomerName}', customer, []
    ) == f'{expected} | Fictional Venue | Fictional Venue'


@pytest.fixture
def app(tmp_path):
    service = Service(Store(tmp_path / 'data'))
    service.seed_demo()
    service.save_settings({'signature': ''})
    return service


def raw_message(app, message_id):
    with app.store.connect() as db:
        return db.execute('SELECT raw FROM messages WHERE id=?', (message_id,)).fetchone()['raw']


def test_standard_invoice_greeting_preserves_company_and_exact_account_mapping(app, tmp_path):
    customers = app.customers()[:2]
    customers[0] = app.save_customer(dict(customers[0], contact='  Alex  '))
    customers[1] = app.save_customer(dict(customers[1], contact=''))
    rows = []
    for customer, number in zip(customers, ('1001', '1002')):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({'/Title': 'FICTIONAL TEST ' + number})
        writer.write(tmp_path / (number + '.pdf'))
        rows.append(dict(CustomerID=customer['id'], InvoiceNumber=number, PDFPath=number + '.pdf'))
    batch = app.prepare_batch(
        [customer['id'] for customer in customers], INVOICE_SUBJECT, INVOICE_BODY,
        invoice_rows=rows, invoice_root=tmp_path,
    )
    for customer, message, number, greeting in zip(customers, batch['messages'], ('1001', '1002'), ('Alex', customers[1]['name'])):
        assert message['body'].splitlines()[0] == f'Hello {greeting},'
        assert message['customer_id'] == customer['id']
        assert message['customer_name'] == customer['name']
        assert message['subject'] == f'Your invoices: {number}'
        assert message['to'] == customer['to']
        assert message['cc'] == customer['cc']
        assert message['bcc'] == customer['bcc']
        assert message['invoice_numbers'] == [number]
        assert app.attachment_path(message['id'], 0).read_bytes() == (tmp_path / (number + '.pdf')).read_bytes()
        parsed = BytesParser(policy=policy.default).parsebytes(raw_message(app, message['id']))
        assert parsed.get_body(preferencelist=('plain',)).get_content().splitlines() == message['body'].splitlines()


@pytest.mark.parametrize('approved_before_edit', [False, True])
def test_contact_edits_only_affect_new_reviews(app, approved_before_edit):
    customer = app.save_customer(dict(app.customers()[0], contact='Alex'))
    batch = app.prepare_batch([customer['id']], 'For {customer_name}', 'Hello {greeting_name},')
    message = batch['messages'][0]
    original_raw = raw_message(app, message['id'])
    if approved_before_edit:
        app.approve_batch(batch['id'], batch['review_digest'])
    app.save_customer(dict(customer, name='Changed Fictional Venue', contact='Morgan'))
    if not approved_before_edit:
        app.approve_batch(batch['id'], batch['review_digest'])
    reopened = Service(Store(app.store.root)).get_batch(batch['id'])
    restored = reopened['messages'][0]
    assert restored['body'] == 'Hello Alex,'
    assert restored['subject'] == 'For ' + customer['name']
    assert restored['customer_name'] == customer['name']
    assert restored['raw_sha256'] == message['raw_sha256']
    assert reopened['review_digest'] == batch['review_digest']
    assert raw_message(app, message['id']) == original_raw
    new_batch = app.prepare_batch([customer['id']], 'For {customer_name}', 'Hello {greeting_name},')
    assert new_batch['messages'][0]['body'] == 'Hello Morgan,'
    assert new_batch['messages'][0]['subject'] == 'For Changed Fictional Venue'
    assert new_batch['messages'][0]['customer_name'] == 'Changed Fictional Venue'
