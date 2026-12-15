"""No-copy sending is SMTP-only and still retains the complete reviewed history."""
from unittest.mock import MagicMock

import pytest

from ceb_emailer import mail
from ceb_emailer.delivery import repair_sent_copies, run_once
from ceb_emailer.mail import MailTransport, MockTransport, Submission
from ceb_emailer.service import Service
from ceb_emailer.storage import Store


class RecordingTransport:
    def __init__(self, state='accepted', filing='filed'):
        self.state = state
        self.filing = filing
        self.submissions = []
        self.filings = []
        self.last_sent_detail = 'Fictional test filing'

    def submit(self, raw, envelope_from, recipients):
        self.submissions.append((raw, envelope_from, list(recipients)))
        if self.state == 'raise':
            raise TimeoutError('Fictional lost SMTP response')
        if self.state == 'partial':
            return Submission('partial', recipients[:1], {a: '550 refused' for a in recipients[1:]}, 'Some refused')
        if self.state == 'failed':
            return Submission('failed', [], {a: '550 refused' for a in recipients}, 'Refused')
        return Submission(self.state, list(recipients), {}, 'Fictional ' + self.state)

    def file_sent(self, raw, message_id, *, reconcile_only=False):
        self.filings.append((message_id, reconcile_only))
        return self.filing


@pytest.fixture
def service(tmp_path):
    svc = Service(Store(tmp_path / 'data'))
    svc.seed_demo()
    svc.save_settings({'mode': 'live', 'smtp_host': 'smtp.example.com',
                       'username': 'sender@example.com', 'from_address': 'sender@example.com',
                       'imap_host': '', 'sent_folder': '', 'sent_policy': 'none', 'rate_seconds': 0})
    return svc


def prepare(service, **kwargs):
    return service.prepare_batch(['DEMO-001'], 'Fictional invoice', 'Hello {greeting_name}', **kwargs)


def message(service, batch):
    return service.get_batch(batch['id'])['messages'][0]


def test_smtp_only_setup_passes_dummy_checks_and_approval_without_mailbox_access(service, monkeypatch):
    forbidden = MagicMock(side_effect=AssertionError('Local review must not open a mailbox or credentials'))
    monkeypatch.setattr(mail, '_open_smtp', forbidden)
    monkeypatch.setattr(mail, '_open_imap', forbidden)
    monkeypatch.setattr(mail, '_password', forbidden)
    batch = prepare(service)
    assert batch['config']['imap_host'] == batch['config']['sent_folder'] == ''
    assert batch['messages'][0]['sent_state'] == 'skipped'
    assert not batch['messages'][0]['errors']
    assert service.check_batch(batch['id'], batch['review_digest'])['ok']
    queued = service.approve_batch(batch['id'], batch['review_digest'])
    assert queued['messages'][0]['state'] == 'queued'
    assert queued['messages'][0]['sent_state'] == 'skipped'
    forbidden.assert_not_called()


def test_no_copy_still_requires_smtp_before_send(service):
    service.save_settings({'mode': 'mock', 'smtp_host': ''})
    batch = prepare(service, delivery_mode='live')
    check = service.check_batch(batch['id'], batch['review_digest'])
    assert not check['ok'] and any('SMTP server' in issue for issue in check['errors'])
    assert not any('IMAP server' in issue or 'Sent folder' in issue for issue in check['errors'])
    with pytest.raises(ValueError, match='SMTP server'):
        service.approve_batch(batch['id'], batch['review_digest'])


def test_no_copy_smtp_completion_retains_snapshot_history_and_finishes_after_restart(service, tmp_path, monkeypatch):
    attachment = tmp_path / 'fictional.txt'
    attachment.write_text('Fictional invoice test; no payment is due.')
    batch = prepare(service, shared_paths=[attachment])
    before = message(service, batch)
    with service.store.connect() as db:
        raw_before = db.execute('SELECT raw FROM messages WHERE id=?', (before['id'],)).fetchone()['raw']
        manifest_before = db.execute('SELECT data FROM batches WHERE id=?', (batch['id'],)).fetchone()['data']
    service.approve_batch(batch['id'], batch['review_digest'])

    smtp = MagicMock()
    smtp.ehlo.return_value = (250, b'hello')
    smtp.mail.return_value = smtp.rcpt.return_value = smtp.data.return_value = (250, b'accepted')
    smtp_constructor = MagicMock(return_value=smtp)
    credentials = MagicMock(return_value='fictional-test-secret')
    imap = MagicMock(side_effect=AssertionError('No-copy delivery must not access IMAP'))
    filing = MagicMock(side_effect=AssertionError('The worker must not request a Sent copy'))
    monkeypatch.setattr(mail.smtplib, 'SMTP_SSL', smtp_constructor)
    monkeypatch.setattr(mail, '_password', credentials)
    monkeypatch.setattr(mail, '_open_imap', imap)
    monkeypatch.setattr(MailTransport, 'file_sent', filing)
    report = run_once(service.store)
    assert report['accepted'] == report['live_submitted'] == 1
    assert report['filed'] == report['filing_pending'] == report['filing_uncertain'] == 0
    restarted = Service(Store(service.store.root))
    assert run_once(restarted.store)['submitted'] == 0
    smtp_constructor.assert_called_once()
    credentials.assert_called_once()
    assert credentials.call_args.args[0]['smtp_host'] == 'smtp.example.com'
    imap.assert_not_called()
    filing.assert_not_called()
    assert smtp.data.call_args.args[0] == raw_before

    after_batch = restarted.get_batch(batch['id'])
    after = after_batch['messages'][0]
    assert after_batch['status'] == 'finished'
    assert after['state'] == 'accepted' and after['sent_state'] == 'skipped'
    assert after['attachments'] == before['attachments']
    assert after['body'] == before['body'] and after['message_id'] == before['message_id']
    assert len(after_batch['approvals']) == 1
    assert 'No mailbox copy requested' in after['result']['sent_copy_detail']
    assert restarted.history()[0]['id'] == before['id']
    with restarted.store.connect() as db:
        assert db.execute('SELECT raw FROM messages WHERE id=?', (before['id'],)).fetchone()['raw'] == raw_before
        assert db.execute('SELECT data FROM batches WHERE id=?', (batch['id'],)).fetchone()['data'] == manifest_before


@pytest.mark.parametrize('state', ['partial', 'failed', 'uncertain', 'raise'])
def test_no_copy_does_not_hide_submission_problems_or_retry(service, state):
    batch = prepare(service)
    service.approve_batch(batch['id'], batch['review_digest'])
    fake = RecordingTransport(state)
    run_once(service.store, lambda cfg: fake)
    after = message(service, batch)
    assert after['state'] == ('uncertain' if state == 'raise' else state)
    assert after['sent_state'] == 'skipped'
    assert service.get_batch(batch['id'])['status'] == 'attention'
    if state == 'partial':
        assert after['result']['accepted'] == ['harbour@example.com']
        assert len(after['result']['rejected']) == 2
    if state in ('uncertain', 'raise'):
        assert after['result']['accepted'] == []
    run_once(Store(service.store.root), lambda cfg: fake)
    assert len(fake.submissions) == 1 and fake.filings == []


@pytest.mark.parametrize(('original', 'changed'), [('none', 'append'), ('append', 'none'), ('provider', 'none')])
def test_copy_policy_is_frozen_at_review_in_both_directions(service, original, changed):
    service.save_settings({'sent_policy': original, 'imap_host': 'imap.example.com', 'sent_folder': 'Sent'})
    batch = prepare(service)
    service.save_settings({'sent_policy': changed})
    assert service.check_batch(batch['id'], batch['review_digest'])['ok']
    service.approve_batch(batch['id'], batch['review_digest'])
    seen = []
    fake = RecordingTransport(filing='pending' if original == 'provider' else 'filed')
    def factory(config):
        seen.append(config['sent_policy'])
        return fake
    run_once(service.store, factory)
    assert seen == [original]
    after = message(service, batch)
    assert after['sent_state'] == {'none': 'skipped', 'append': 'filed', 'provider': 'pending'}[original]
    assert len(fake.filings) == (0 if original == 'none' else 1)
    assert service.settings()['sent_policy'] == changed
    assert service.get_batch(batch['id'])['config']['sent_policy'] == original


@pytest.mark.parametrize('transport_class', [MailTransport, MockTransport])
@pytest.mark.parametrize('mode', ['mock', 'live', 'live_test'])
def test_direct_no_copy_filing_never_parses_or_connects(service, monkeypatch, transport_class, mode):
    forbidden = MagicMock(side_effect=AssertionError('No-copy filing must not access IMAP or credentials'))
    monkeypatch.setattr(mail, '_open_imap', forbidden)
    monkeypatch.setattr(mail, '_password', forbidden)
    transport = transport_class(dict(service.settings(), mode=mode))
    assert transport.file_sent(b'not parsed or sent', '<fictional@example.com>', reconcile_only=True) == 'skipped'
    assert 'No mailbox copy requested' in transport.last_sent_detail
    assert not getattr(transport, 'sent_ids', set())
    forbidden.assert_not_called()


def test_no_copy_repair_refuses_to_create_a_copy(service):
    batch = prepare(service)
    service.approve_batch(batch['id'], batch['review_digest'])
    fake = RecordingTransport()
    run_once(service.store, lambda cfg: fake)
    with pytest.raises(ValueError, match='not requested'):
        repair_sent_copies(service.store, [message(service, batch)['id']], lambda cfg: fake)
    assert len(fake.submissions) == 1 and fake.filings == []
    assert 'sent_filing_override' not in message(service, batch)['result']


def test_legacy_provider_still_searches_and_waits_without_append(service, monkeypatch):
    service.save_settings({'sent_policy': 'provider', 'imap_host': 'imap.example.com', 'sent_folder': 'Sent'})
    batch = prepare(service)
    service.approve_batch(batch['id'], batch['review_digest'])
    smtp = RecordingTransport()
    imap = MagicMock()
    imap.select.return_value = ('OK', [b'0'])
    imap.uid.return_value = ('OK', [b''])
    opened = MagicMock(return_value=imap)
    monkeypatch.setattr(mail, '_open_imap', opened)
    def factory(config):
        transport = MailTransport(config)
        transport.submit = smtp.submit
        return transport
    run_once(service.store, factory)
    run_once(Store(service.store.root), factory)
    assert len(smtp.submissions) == 1
    assert opened.call_count == 2
    imap.append.assert_not_called()
    assert message(service, batch)['sent_state'] == 'pending'
    assert service.get_batch(batch['id'])['status'] == 'attention'


def test_mixed_accepted_and_partial_no_copy_batch_stays_attention(service):
    batch = service.prepare_batch(['DEMO-001', 'DEMO-002'], 'Fictional', 'Hello {greeting_name}')
    service.approve_batch(batch['id'], batch['review_digest'])
    class MixedTransport(RecordingTransport):
        def submit(self, raw, envelope_from, recipients):
            self.state = 'partial' if self.submissions else 'accepted'
            return super().submit(raw, envelope_from, recipients)
    fake = MixedTransport()
    run_once(service.store, lambda cfg: fake)
    rows = service.get_batch(batch['id'])['messages']
    assert all(row['sent_state'] == 'skipped' for row in rows)
    assert [row['state'] for row in rows] == ['accepted', 'partial']
    assert service.get_batch(batch['id'])['status'] == 'attention'
    assert len(fake.submissions) == 2 and fake.filings == []


@pytest.mark.parametrize('mode', ['live', 'live_test'])
@pytest.mark.parametrize('entered_password', [False, True])
def test_no_copy_connection_test_authenticates_only_smtp(service, monkeypatch, mode, entered_password):
    config = dict(service.settings(), mode=mode)
    smtp = MagicMock()
    smtp.ehlo.return_value = (250, b'hello')
    constructor = MagicMock(return_value=smtp)
    password = MagicMock(return_value='fictional-saved-secret')
    forbidden = MagicMock(side_effect=AssertionError('SMTP-only connection test must not access IMAP'))
    monkeypatch.setattr(mail.smtplib, 'SMTP_SSL', constructor)
    monkeypatch.setattr(mail, '_password', password)
    monkeypatch.setattr(mail, '_open_imap', forbidden)
    monkeypatch.setattr(mail, '_folders', forbidden)
    stages = []
    options = {'password': 'fictional-entered-secret'} if entered_password else {}
    result = mail.test_connections(config, progress=stages.append, **options)
    assert result['ok'] is result['smtp'] is True
    assert result['imap'] is None and result['imap_skipped'] is True
    assert result['folders'] == []
    assert 'SMTP authentication succeeded' in result['detail'] and 'IMAP is not needed' in result['detail']
    assert any('SMTP' in stage for stage in stages)
    if entered_password:
        password.assert_not_called()
    else:
        password.assert_called_once_with(config)
    secret = 'fictional-entered-secret' if entered_password else 'fictional-saved-secret'
    smtp.login.assert_called_once_with(config['username'], secret)
    assert constructor.call_args.kwargs['timeout'] == 12
    smtp.quit.assert_called_once()
    forbidden.assert_not_called()
    for method in ('mail', 'rcpt', 'data', 'sendmail', 'send_message'):
        getattr(smtp, method).assert_not_called()


def test_no_copy_connection_test_reports_smtp_failure_without_imap(service, monkeypatch):
    smtp = MagicMock(side_effect=RuntimeError('Fictional SMTP login refused'))
    forbidden = MagicMock(side_effect=AssertionError('No IMAP or folder access is allowed'))
    monkeypatch.setattr(mail, '_open_smtp', smtp)
    monkeypatch.setattr(mail, '_open_imap', forbidden)
    monkeypatch.setattr(mail, '_folders', forbidden)
    result = mail.test_connections(service.settings(), password='fictional-entered-secret')
    assert not result['ok'] and not result['smtp']
    assert result['imap'] is None and result['imap_skipped'] is True and result['folders'] == []
    assert 'Fictional SMTP login refused' in result['detail']
    smtp.assert_called_once()
    forbidden.assert_not_called()


def test_no_copy_connection_test_missing_saved_password_is_local_failure(service, monkeypatch):
    password = MagicMock(side_effect=RuntimeError('Fictional locked wallet'))
    forbidden = MagicMock(side_effect=AssertionError('No connections without credentials'))
    monkeypatch.setattr(mail, '_password', password)
    monkeypatch.setattr(mail, '_open_smtp', forbidden)
    monkeypatch.setattr(mail, '_open_imap', forbidden)
    monkeypatch.setattr(mail, '_folders', forbidden)
    result = mail.test_connections(service.settings())
    assert not result['ok'] and not result['smtp']
    assert result['imap'] is None and result['imap_skipped'] is True and result['folders'] == []
    assert 'Fictional locked wallet' in result['detail']
    password.assert_called_once()
    forbidden.assert_not_called()


def test_no_copy_mock_connection_test_skips_imap_and_credentials(service, monkeypatch):
    forbidden = MagicMock(side_effect=AssertionError('Mock testing must not use credentials or network'))
    for target in ('_password', '_open_smtp', '_open_imap', '_folders'):
        monkeypatch.setattr(mail, target, forbidden)
    result = mail.test_connections(dict(service.settings(), mode='mock'))
    assert result['ok'] and result['smtp']
    assert result['imap'] is None and result['imap_skipped'] is True and result['folders'] == []
    assert 'Mock mode' in result['detail']
    forbidden.assert_not_called()
