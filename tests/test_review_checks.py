"""Local review checks never submit, queue, discover folders or read credentials."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

import pytest
from pypdf import PdfWriter

from ceb_emailer import delivery, mail
from ceb_emailer.invoices import scan_invoice_folder
from ceb_emailer.service import Service, digest
from ceb_emailer.storage import Store


@pytest.fixture
def app(tmp_path):
    service = Service(Store(tmp_path / 'data'))
    service.save_customer(dict(id='ONE', name='First Fictional Venue', contact='Alex',
                               to=['first@example.com'], cc=['shared@example.com'],
                               bcc=['private@example.com']))
    service.save_customer(dict(id='TWO', name='Second Fictional Venue',
                               to=['second@example.com'], cc=['shared@example.com'], bcc=[]))
    return service


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / 'First Fictional Venue_2026-11-30_1001.pdf'
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({'/Title': 'FICTIONAL TEST, NOT PAYABLE'})
    writer.write(path)
    return path


def saved_rows(app):
    with app.store.connect() as db:
        return {name: [tuple(row) for row in db.execute('SELECT * FROM ' + name + ' ORDER BY rowid')]
                for name in ('settings', 'customers', 'batches', 'messages', 'approvals', 'worker_state', 'preferences')}


def prepare(app, pdf=None, **options):
    return app.prepare_batch(['ONE', 'TWO'], 'For {customer_name}', 'Hello {greeting_name},',
                             shared_paths=[pdf] if pdf else [], **options)


def test_per_review_live_override_leaves_legacy_settings_and_snapshots_unchanged(app, monkeypatch):
    app.save_settings({'mode': 'live_test', 'sent_folder': 'Sent',
                       'allowlist': ['first@example.com', 'shared@example.com', 'private@example.com']})
    original = app.prepare_batch(['ONE'], 'Old', 'Fictional test', dummy=True)
    before = saved_rows(app)
    monkeypatch.setattr(app.store, 'save_settings', lambda *_args, **_kw: pytest.fail('Preparing wrote settings'))
    current = prepare(app, delivery_mode='live')
    assert current['config']['mode'] == 'live' and not current['dummy']
    assert app.settings()['mode'] == 'live_test'
    assert saved_rows(app)['settings'] == before['settings']
    assert app.get_batch(original['id']) == original
    assert app.check_batch(current['id'], current['review_digest'])['ok']
    app.approve_batch(current['id'], current['review_digest'])
    assert app.get_batch(current['id'])['status'] == 'queued'


@pytest.mark.parametrize('mode', ['mock', 'live', 'live_test', 'unsupported'])
def test_override_is_validated_without_saving_it(app, mode):
    app.save_settings({'sent_folder': 'Sent'})
    if mode == 'unsupported':
        with pytest.raises(ValueError, match='mode'):
            prepare(app, delivery_mode=mode)
        assert not app.list_batches()
    elif mode == 'live_test':
        with pytest.raises(ValueError, match='dummy'):
            prepare(app, delivery_mode=mode)
    else:
        batch = prepare(app, delivery_mode=mode)
        assert batch['config']['mode'] == mode
    assert app.settings()['mode'] == 'mock'


def test_legacy_default_remains_a_simulation_and_does_not_write_settings(app, monkeypatch):
    before = saved_rows(app)['settings']
    monkeypatch.setattr(app.store, 'save_settings', lambda *_args, **_kw: pytest.fail('Preparing wrote settings'))
    batch = prepare(app)
    assert batch['config']['mode'] == 'mock'
    assert saved_rows(app)['settings'] == before
    assert app.check_batch(batch['id'], batch['review_digest'])['ok']
    app.approve_batch(batch['id'], batch['review_digest'])
    assert app.get_batch(batch['id'])['config']['mode'] == 'mock'


def test_monthly_invoice_preparation_passes_the_explicit_batch_mode(app, pdf):
    entries = scan_invoice_folder(pdf.parent, app.customers())
    batch = app.prepare_invoice_folder_batch(pdf.parent, entries, 'Invoices {invoice_numbers}', 'Hello',
                                             month='2026-11', delivery_mode='live')
    assert batch['config']['mode'] == 'live'
    assert batch['messages'][0]['invoice_numbers'] == ['1001']
    assert batch['messages'][0]['errors']
    assert app.settings()['mode'] == 'mock'


@pytest.mark.parametrize('scheduled', [False, True])
def test_incomplete_setup_can_be_previewed_but_not_approved(app, pdf, scheduled):
    batch = prepare(app, pdf, delivery_mode='live')
    assert all(message['errors'] for message in batch['messages'])
    assert 'Sent folder' in batch['messages'][0]['errors'][0]
    report = app.check_batch(batch['id'], batch['review_digest'])
    assert not report['ok'] and report['checked_messages'] == 2
    when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat() if scheduled else None
    with pytest.raises(ValueError, match='Sending setup is incomplete'):
        app.approve_batch(batch['id'], batch['review_digest'], when)
    assert app.get_batch(batch['id'])['status'] == 'review'
    assert app.get_batch(batch['id'])['approvals'] == []
    # Saving today's settings must never change this old frozen review.
    app.save_settings({'sent_folder': 'Sent'})
    with pytest.raises(ValueError, match='Sending setup is incomplete'):
        app.approve_batch(batch['id'], batch['review_digest'])
    replacement = prepare(app, pdf, delivery_mode='live')
    assert app.check_batch(replacement['id'], replacement['review_digest'])['ok']
    app.approve_batch(replacement['id'], replacement['review_digest'])
    assert app.get_batch(replacement['id'])['status'] == 'queued'


def test_incomplete_frozen_setup_cannot_be_reapproved_as_overdue(app):
    batch = prepare(app, delivery_mode='live')
    with app.store.connect() as db:
        db.execute("UPDATE batches SET status='overdue' WHERE id=?", (batch['id'],))
        db.execute("UPDATE messages SET state='overdue' WHERE batch_id=?", (batch['id'],))
    app.save_settings({'sent_folder': 'Sent'})
    with pytest.raises(ValueError, match='Sending setup is incomplete'):
        app.reapprove_overdue(batch['id'], batch['review_digest'])
    assert app.get_batch(batch['id'])['status'] == 'overdue'
    assert not app.get_batch(batch['id'])['approvals']


def test_all_messages_checked_with_no_network_credentials_queue_or_mutations(app, pdf, monkeypatch):
    app.save_settings({'sent_folder': 'Sent'})
    batch = prepare(app, pdf, delivery_mode='live')
    pdf.unlink()  # The checked attachments must be the frozen copies, not source files.
    before = saved_rows(app)
    def forbidden(*_args, **_kwargs):
        pytest.fail('A local dummy run used sending, credentials or mutable source files')
    for module, name in ((delivery, 'run_once'), (mail, 'MailTransport'), (mail, 'MockTransport'),
                         (mail, '_password'), (mail, '_secure_backend'), (mail, '_open_smtp'), (mail, '_open_imap'),
                         (mail, 'save_password'), (mail, 'test_connections')):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr(app, 'approve_batch', forbidden)
    monkeypatch.setattr(app, 'save_settings', forbidden)
    monkeypatch.setattr(app, '_read_attachment', forbidden)
    report = app.check_batch(batch['id'], batch['review_digest'])
    assert report['ok'] and not report['errors']
    assert report['message_count'] == report['checked_messages'] == 2
    assert report['recipient_count'] == 5
    assert report['unique_recipient_count'] == 4
    assert report['attachment_count'] == 2
    assert len(report['messages']) == 2
    assert any('Shared recipient' in warning for warning in report['warnings'])
    assert 'No emails were sent or queued' in report['detail']
    assert 'Mailbox existence' in report['detail']
    assert saved_rows(app) == before


def test_checks_and_approval_use_frozen_account_authorization(app):
    app.save_settings({'sent_folder': 'Original Sent'})
    batch = prepare(app, delivery_mode='live')
    app.save_settings({'username': 'different@example.net', 'from_address': 'different@example.net',
                       'smtp_host': 'smtp.example.net', 'sent_folder': 'Different Sent'})
    assert app.check_batch(batch['id'], batch['review_digest'])['ok']
    app.approve_batch(batch['id'], batch['review_digest'])
    stored = app.get_batch(batch['id'])
    assert stored['config']['from_address'] == batch['config']['from_address']
    assert stored['config']['sent_folder'] == 'Original Sent'


def test_legacy_live_test_uses_its_original_allowlist_after_settings_change(app):
    app.save_settings({'mode': 'live_test', 'sent_folder': 'Sent',
                       'allowlist': ['first@example.com', 'shared@example.com', 'private@example.com']})
    batch = app.prepare_batch(['ONE'], 'Old controlled test', 'Fictional test', dummy=True)
    app.save_settings({'mode': 'mock', 'allowlist': []})
    assert app.check_batch(batch['id'], batch['review_digest'])['ok']
    app.approve_batch(batch['id'], batch['review_digest'])
    assert app.get_batch(batch['id'])['config']['mode'] == 'live_test'
    assert app.settings()['mode'] == 'mock' and app.settings()['allowlist'] == []


@pytest.mark.parametrize(('field', 'label'), [('smtp_host', 'SMTP server'), ('imap_host', 'IMAP server')])
def test_each_missing_server_is_a_visible_preview_error_and_blocks_sending(app, field, label):
    app.save_settings({field: '', 'sent_folder': 'Sent'})
    batch = prepare(app, delivery_mode='live')
    report = app.check_batch(batch['id'], batch['review_digest'])
    assert not report['ok'] and any(label in issue for issue in report['errors'])
    with pytest.raises(ValueError, match=label):
        app.approve_batch(batch['id'], batch['review_digest'])
    assert not app.get_batch(batch['id'])['approvals']


@pytest.mark.parametrize('tamper', ['raw', 'manifest', 'message', 'wrong_digest'])
def test_tampering_is_reported_without_hiding_other_messages_or_mutating_state(app, pdf, tamper):
    app.save_settings({'sent_folder': 'Sent'})
    batch = prepare(app, pdf, delivery_mode='live')
    review_digest = batch['review_digest']
    with app.store.connect() as db:
        if tamper == 'raw':
            db.execute('UPDATE messages SET raw=? WHERE id=?', (b'malformed changed bytes', batch['messages'][1]['id']))
        elif tamper == 'manifest':
            manifest = json.loads(db.execute('SELECT data FROM batches WHERE id=?', (batch['id'],)).fetchone()['data'])
            manifest['config']['sent_folder'] = 'Changed folder'
            db.execute('UPDATE batches SET data=? WHERE id=?', (json.dumps(manifest), batch['id']))
        elif tamper == 'message':
            data = dict(batch['messages'][1], subject='Changed subject')
            for key in ('state', 'sent_state', 'result', 'updated_at'):
                data.pop(key)
            db.execute('UPDATE messages SET data=? WHERE id=?', (json.dumps(data), data['id']))
        else:
            review_digest = 'not-the-reviewed-digest'
    before = saved_rows(app)
    report = app.check_batch(batch['id'], review_digest)
    assert not report['ok'] and report['errors']
    assert report['checked_messages'] == 2
    if tamper in ('raw', 'message'):
        assert not report['messages'][0]['errors']
        assert report['messages'][1]['errors']
    assert saved_rows(app) == before


@pytest.mark.parametrize('changed', ['pdf', 'recipient', 'body'])
def test_deep_frozen_copy_checks_go_beyond_manifest_hashes(app, pdf, changed):
    app.save_settings({'sent_folder': 'Sent'})
    batch = prepare(app, pdf, delivery_mode='live')
    with app.store.connect() as db:
        manifest = json.loads(db.execute('SELECT data FROM batches WHERE id=?', (batch['id'],)).fetchone()['data'])
        data = manifest['messages'][1]
        raw = db.execute('SELECT raw FROM messages WHERE id=?', (data['id'],)).fetchone()['raw']
        message = BytesParser(policy=policy.default).parsebytes(raw)
        if changed == 'pdf':
            part = next(message.iter_attachments())
            replacement = b'fictional corrupt PDF bytes'
            part.set_content(replacement, maintype='application', subtype='pdf')
            part.add_header('Content-Disposition', 'attachment', filename=data['attachments'][0]['name'])
            data['attachments'][0].update(size=len(replacement), sha256=hashlib.sha256(replacement).hexdigest())
        elif changed == 'recipient':
            message.replace_header('To', 'different@example.com')
        else:
            message.get_body(preferencelist=('plain',)).set_content('A different body')
        raw = message.as_bytes(policy=policy.SMTP)
        data['raw_sha256'] = hashlib.sha256(raw).hexdigest()
        manifest.pop('review_digest')
        manifest['review_digest'] = digest(manifest)
        db.execute('UPDATE messages SET data=?,raw=? WHERE id=?', (json.dumps(data), raw, data['id']))
        db.execute('UPDATE batches SET data=? WHERE id=?', (json.dumps(manifest), batch['id']))
    report = app.check_batch(batch['id'], manifest['review_digest'])
    assert not report['ok'] and not report['messages'][0]['errors']
    assert report['messages'][1]['errors']
    assert any({'pdf': 'PDF', 'recipient': 'To header', 'body': 'message body'}[changed] in issue
               for issue in report['messages'][1]['errors'])


def test_loading_fictional_examples_does_not_require_a_global_mode_switch(tmp_path):
    app = Service(Store(tmp_path))
    app.save_settings({'mode': 'live', 'sent_folder': 'Sent'})
    app.seed_demo()
    assert len(app.customers()) == 3
    assert app.settings()['mode'] == 'live'
    assert not app.list_batches()
