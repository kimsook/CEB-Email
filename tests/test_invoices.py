import hashlib
from pathlib import Path

import pytest
from pypdf import PdfWriter

from ceb_emailer.invoices import invoice_details, normalise_company, parse_invoice_filename, scan_invoice_folder
from ceb_emailer.service import Service
from ceb_emailer.storage import Store


@pytest.fixture
def app(tmp_path):
    service = Service(Store(tmp_path / 'data'))
    service.seed_demo()
    return service


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / 'Monthly invoices' / '2026-11'
    root.mkdir(parents=True)
    return root


def pdf(folder, name, title=None):
    path = folder / name
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({'/Title': title or name})
    writer.write(path)
    return path


def save_assignment(entry, **changes):
    return {entry['relative_path']: {key: changes.get(key, entry[key]) for key in ('sha256', 'customer_id', 'invoice_date', 'invoice_number')}}


def test_scan_parses_dates_references_and_top_level_pdfs_without_modification(app, folder):
    names = ['Harbour Arts (fictional)_2026-11-30_DEMO-1001.pdf',
             'Orchard Theatre (fictional) 2026-11-30_00002.PDF']
    for name in names:
        pdf(folder, name)
    (folder / 'notes.txt').write_text('Not an invoice')
    (folder / 'nested').mkdir()
    pdf(folder / 'nested', 'Nested_2026-11-30_99.pdf')
    before = {p: p.read_bytes() for p in folder.rglob('*') if p.is_file()}
    entries = scan_invoice_folder(folder, app.customers())
    assert len(entries) == 2
    assert [entry['customer_id'] for entry in entries] == ['DEMO-001', 'DEMO-002']
    assert [entry['invoice_number'] for entry in entries] == ['DEMO-1001', '00002']
    assert all(entry['month'] == '2026-11' and entry['match'] == 'exact' and not entry['errors'] for entry in entries)
    assert all(entry['sha256'] == hashlib.sha256((folder / entry['relative_path']).read_bytes()).hexdigest() for entry in entries)
    assert {p: p.read_bytes() for p in before} == before


def test_company_normalisation_is_full_and_keeps_parenthetical_words(app, folder):
    assert normalise_company('  Café—Arts  ’ Venue ') == normalise_company('CAFE\u0301-ARTS \' VENUE')
    pdf(folder, 'HARBOUR—ARTS (FICTIONAL)_2026-11-30_1.pdf')
    pdf(folder, 'Harbour Arts (fictional) (MD)_2026-11-30_2.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    exact = next(entry for entry in entries if '(MD)' not in entry['filename'])
    extra = next(entry for entry in entries if '(MD)' in entry['filename'])
    assert exact['customer_id'] == 'DEMO-001'
    assert extra['customer_id'] == '' and extra['match'] == 'unresolved'


@pytest.mark.parametrize('apostrophe',["'",'’','‘','ʼ'])
def test_internal_apostrophes_match_names_without_apostrophes(app,folder,apostrophe):
    app.save_customer(dict(id='KENN-TEST',name='Kennys Lucan',to=['venue@example.com']))
    pdf(folder,f'Kenny{apostrophe}s Lucan_2026-11-30_19576.pdf')
    entry=scan_invoice_folder(folder,app.customers())[0]
    assert entry['customer_id']=='KENN-TEST' and entry['match']=='exact' and entry['errors']==[]
    assert normalise_company("O'Dwyer's Venue")==normalise_company('ODwyers Venue')
    assert normalise_company('Kenny s Lucan')!=normalise_company('Kennys Lucan')
    assert normalise_company('Kenny-s Lucan')!=normalise_company('Kennys Lucan')


@pytest.mark.parametrize('duplicate_active',[False,True])
def test_apostrophe_variants_of_duplicate_accounts_stay_unassigned(app,folder,duplicate_active):
    app.save_customer(dict(id='KENN-ONE',name='Kennys Lucan',to=['one@example.com']))
    app.save_customer(dict(id='KENN-TWO',name='Kenny’s Lucan',to=['two@example.com'],active=duplicate_active))
    pdf(folder,"Kenny's Lucan_2026-11-30_19576.pdf")
    entry=scan_invoice_folder(folder,app.customers())[0]
    assert entry['customer_id']=='' and 'Several accounts' in entry['status']


@pytest.mark.parametrize('duplicate_active', [False, True])
def test_ambiguous_names_stay_unassigned_including_inactive_duplicate(app, folder, duplicate_active):
    customer = app.customers()[0]
    app.save_customer(dict(customer, id='DUPLICATE', active=duplicate_active))
    pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf')
    entry = scan_invoice_folder(folder, app.customers())[0]
    assert entry['customer_id'] == '' and 'Several accounts' in entry['status']


def test_inactive_and_unknown_company_names_are_not_assigned(app, folder):
    customer = app.customers()[0]
    app.save_customer(dict(customer, active=False))
    pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf')
    pdf(folder, 'Completely Different Venue_2026-11-30_2.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    assert all(entry['customer_id'] == '' for entry in entries)


def test_malformed_filename_and_invalid_calendar_date_remain_visible(app, folder):
    pdf(folder, 'An unnamed invoice.pdf')
    pdf(folder, 'Harbour Arts (fictional)_2026-02-30_1001.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    assert len(entries) == 2 and all(entry['errors'] and not entry['month'] for entry in entries)
    assert all(entry['status'] == 'Invoice details need correction' for entry in entries)
    assert parse_invoice_filename('Company_2026-11-30_001.pdf')['invoice_number'] == '001'


def test_saved_manual_details_require_same_bytes_and_active_customer(app, folder):
    path = pdf(folder, 'Unmatched invoice.pdf')
    original = scan_invoice_folder(folder, app.customers())[0]
    assignments = save_assignment(original, customer_id='DEMO-002', invoice_date='2026-11-30', invoice_number='MANUAL-1')
    restored = scan_invoice_folder(folder, app.customers(), assignments)[0]
    assert restored['customer_id'] == 'DEMO-002' and restored['match'] == 'manual'
    assert restored['invoice_number'] == 'MANUAL-1' and restored['month'] == '2026-11' and restored['errors'] == []
    customer = app.customers()[1]
    app.save_customer(dict(customer, active=False))
    assert scan_invoice_folder(folder, app.customers(), assignments)[0]['customer_id'] == ''
    app.save_customer(dict(customer, active=True))
    pdf(folder, path.name, 'Replaced PDF')
    changed = scan_invoice_folder(folder, app.customers(), assignments)[0]
    assert changed['customer_id'] == '' and changed['match'] == 'changed' and changed['warnings']


def test_outside_symlink_is_visible_but_cannot_be_issued(app, folder, tmp_path):
    outside = pdf(tmp_path, 'Outside_2026-11-30_1.pdf')
    link = folder / 'Harbour Arts (fictional)_2026-11-30_1.pdf'
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip('Creating symbolic links is unavailable.')
    entry = scan_invoice_folder(folder, app.customers())[0]
    assert entry['sha256'] == '' and entry['errors'] and entry['customer_id'] == ''
    entry['customer_id'] = 'DEMO-001'
    with pytest.raises(ValueError, match='inside'):
        app.prepare_invoice_folder_batch(folder, [entry], 'Invoices', 'Hello', month='2026-11')
    assert app.list_batches() == []


@pytest.mark.parametrize('relative', ['../outside.pdf', r'..\outside.pdf', 'nested/invoice.pdf', '/invoice.pdf'])
def test_issue_rejects_non_top_level_paths(app, folder, relative):
    entry = {'relative_path': relative, 'customer_id': 'DEMO-001', 'invoice_date': '2026-11-30', 'invoice_number': '1', 'sha256': 'x' * 64}
    with pytest.raises(ValueError, match='top-level'):
        app.prepare_invoice_folder_batch(folder, [entry], 'Invoices', 'Hello', month='2026-11')


def test_selected_month_and_invoice_reference_duplicates_are_enforced(app, folder):
    pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf')
    pdf(folder, 'Harbour Arts (fictional)_2026-12-31_2.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    with pytest.raises(ValueError, match='outside the selected month'):
        app.prepare_invoice_folder_batch(folder, entries, 'Invoices', 'Hello', month='2026-11')
    entries[1].update(invoice_date='2026-11-30', invoice_number=entries[0]['invoice_number'])
    with pytest.raises(ValueError, match='Duplicate invoice'):
        app.prepare_invoice_folder_batch(folder, entries, 'Invoices', 'Hello', month='2026-11')
    with pytest.raises(ValueError, match='same PDF'):
        app.prepare_invoice_folder_batch(folder, [entries[0], entries[0]], 'Invoices', 'Hello', month='2026-11')
    assert app.list_batches() == []


def test_issue_groups_exact_pdfs_per_customer_even_with_shared_recipient(app, folder, monkeypatch):
    for customer in app.customers():
        app.save_customer(dict(customer, to=['shared@example.com'], cc=[], bcc=[]))
    paths = [pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf'),
             pdf(folder, 'Harbour Arts (fictional)_2026-11-30_2.pdf'),
             pdf(folder, 'Orchard Theatre (fictional)_2026-11-30_1.pdf')]
    import ceb_emailer.mail as mail
    monkeypatch.setattr(mail, '_open_smtp', lambda *args, **kwargs: pytest.fail('Preparing invoices must never connect to SMTP'))
    entries = scan_invoice_folder(folder, app.customers())
    batch = app.prepare_invoice_folder_batch(folder, entries, 'Invoices {invoice_numbers}', 'Hello {customer_name}', month='2026-11')
    one, two = batch['messages']
    assert one['customer_id'] == 'DEMO-001' and one['invoice_numbers'] == ['1', '2']
    assert two['customer_id'] == 'DEMO-002' and two['invoice_numbers'] == ['1']
    assert one['to'] == two['to'] == ['shared@example.com']
    assert [app.attachment_path(one['id'], i).read_bytes() for i in range(2)] == [p.read_bytes() for p in paths[:2]]
    assert app.attachment_path(two['id'], 0).read_bytes() == paths[2].read_bytes()
    assert all(message['state'] == 'review' for message in batch['messages'])
    with app.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0] == 0
    original = paths[0].read_bytes()
    paths[0].write_bytes(b'Changed source after review')
    assert app.attachment_path(one['id'], 0).read_bytes() == original


def test_file_replaced_after_scanning_is_held_before_any_review(app, folder):
    path = pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    pdf(folder, path.name, 'Different invoice bytes')
    with pytest.raises(ValueError, match='changed after scanning'):
        app.prepare_invoice_folder_batch(folder, entries, 'Invoices', 'Hello', month='2026-11')
    assert app.list_batches() == []


def test_file_replaced_between_fingerprint_and_embedding_is_also_held(app, folder, monkeypatch):
    path = pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    read_attachment = app._read_attachment
    def replace_before_read(source, config):
        pdf(folder, path.name, 'Changed between validation and raw message creation')
        return read_attachment(source, config)
    monkeypatch.setattr(app, '_read_attachment', replace_before_read)
    with pytest.raises(ValueError, match='changed after scanning'):
        app.prepare_invoice_folder_batch(folder, entries, 'Invoices', 'Hello', month='2026-11')
    assert app.list_batches() == []


@pytest.mark.parametrize('date_value,number', [('2026-02-30', '1'), ('20261130', '1'), ('2026-11-30', ''), ('2026-11-30', '1\n2')])
def test_manual_invoice_details_require_valid_calendar_date_and_reference(date_value, number):
    with pytest.raises(ValueError):
        invoice_details(date_value, number)


def test_preferences_survive_restart_outside_account_config(app, folder):
    state = {'folder': str(folder), 'month': '2026-11', 'assignments': {str(folder.resolve()): {'Invoice.pdf': {'sha256': 'a' * 64, 'customer_id': 'DEMO-001'}}}}
    before = app.settings()
    app.store.save_preference('invoice_workspace', state)
    app.store.save_preference('invoice_template_id', 'demo-invoices')
    reopened = Store(app.store.root)
    assert reopened.get_preference('invoice_workspace') == state
    assert reopened.get_preference('invoice_template_id') == 'demo-invoices'
    assert reopened.get_preference('missing', {}) == {}
    assert app.settings() == before


def test_invoice_usage_warns_for_real_queues_and_acceptance_but_not_mock_or_unsent(app, folder):
    path = pdf(folder, 'Lighthouse Events (fictional)_2026-11-30_1.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    assert app.invoice_usage(entries) == {}
    mock = app.prepare_batch(['DEMO-003'], 'Mock', 'Body', shared_paths=[path])
    with app.store.connect() as db:
        db.execute("UPDATE messages SET state='accepted' WHERE batch_id=?", (mock['id'],))
    app.save_settings({'mode': 'live_test', 'sent_folder': 'Sent', 'allowlist': ['events@example.com']})
    review = app.prepare_batch(['DEMO-003'], 'Review', 'Body', shared_paths=[path], dummy=True)
    queued = app.prepare_batch(['DEMO-003'], 'Queue', 'Body', shared_paths=[path], dummy=True)
    app.approve_batch(queued['id'], queued['review_digest'])
    accepted = app.prepare_batch(['DEMO-003'], 'Accepted', 'Body', shared_paths=[path], dummy=True)
    failed = app.prepare_batch(['DEMO-003'], 'Failed', 'Body', shared_paths=[path], dummy=True)
    with app.store.connect() as db:
        db.execute("UPDATE messages SET state='accepted' WHERE batch_id=?", (accepted['id'],))
        db.execute("UPDATE messages SET state='failed' WHERE batch_id=?", (failed['id'],))
    usage = app.invoice_usage(entries)
    assert usage == {entries[0]['sha256']: [
        {'batch_id': queued['id'], 'customer_id': 'DEMO-003', 'state': 'queued'},
        {'batch_id': accepted['id'], 'customer_id': 'DEMO-003', 'state': 'accepted'}]}
    assert review['id'] not in str(usage) and mock['id'] not in str(usage) and failed['id'] not in str(usage)
    assert app.invoice_usage([]) == {}


@pytest.mark.parametrize('other_company', ['Harbour Arts (fictional)', 'Orchard Theatre (fictional)'])
def test_identical_pdf_contents_in_different_filenames_or_accounts_are_held(app, folder, other_company):
    original = pdf(folder, 'Harbour Arts (fictional)_2026-11-30_1.pdf')
    copy = folder / f'{other_company}_2026-11-30_2.pdf'
    copy.write_bytes(original.read_bytes())
    entries = scan_invoice_folder(folder, app.customers())
    assert len(entries) == 2 and all(entry['customer_id'] for entry in entries)
    with pytest.raises(ValueError, match='same PDF contents'):
        app.prepare_invoice_folder_batch(folder, entries, 'Invoices', 'Hello', month='2026-11')
    assert app.list_batches() == []


def test_repeated_queued_invoice_warning_is_frozen_into_valid_review(app, folder):
    path = pdf(folder, 'Lighthouse Events (fictional)_2026-11-30_1.pdf')
    entries = scan_invoice_folder(folder, app.customers())
    app.save_settings({'mode': 'live_test', 'sent_folder': 'Sent', 'allowlist': ['events@example.com']})
    prior = app.prepare_invoice_folder_batch(folder, entries, 'Prior', 'Body', dummy=True, month='2026-11')
    app.approve_batch(prior['id'], prior['review_digest'])
    repeated = app.prepare_invoice_folder_batch(folder, entries, 'Repeated', 'Body', dummy=True, month='2026-11')
    message = repeated['messages'][0]
    warning = next(warning for warning in message['warnings'] if prior['id'] in warning)
    assert 'queued' in warning and 'A/C DEMO-003' in warning and path.name in warning and 'intentional repeat' in warning
    reopened = Service(Store(app.store.root)).get_batch(repeated['id'])
    assert warning in reopened['messages'][0]['warnings']
    with app.store.connect() as db:
        raw = db.execute('SELECT raw FROM messages WHERE id=?', (message['id'],)).fetchone()['raw']
        assert b'intentional repeat' not in raw
    # Warnings are part of the immutable reviewed manifest and its digest.
    app.approve_batch(reopened['id'], reopened['review_digest'])
    assert app.get_batch(reopened['id'])['messages'][0]['state'] == 'queued'
