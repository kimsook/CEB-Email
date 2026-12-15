import smtplib
import ssl
from email import policy
from email.message import EmailMessage
from unittest.mock import MagicMock

import keyring
import pytest
from ceb_emailer import mail
from ceb_emailer.storage import DEFAULTS


@pytest.fixture
def config():
    return dict(DEFAULTS,mode='live',sent_folder='Sent')


@pytest.fixture
def raw():
    m=EmailMessage(policy=policy.SMTP)
    m['From']='abass@ceb.ie'
    m['To']='to@example.com'
    m['Subject']='Dummy test'
    m['Message-ID']='<test@ceb.ie>'
    m.set_content('Fictional test only')
    return m.as_bytes()


@pytest.fixture
def smtp(monkeypatch):
    client=MagicMock()
    client.ehlo.return_value=(250,b'hello')
    client.mail.return_value=(250,b'accepted')
    client.rcpt.return_value=(250,b'ok')
    client.data.return_value=(250,b'queued')
    constructor=MagicMock(return_value=client)
    monkeypatch.setattr(mail,'_password',lambda c:'fictional-secret')
    monkeypatch.setattr(mail.smtplib,'SMTP_SSL',constructor)
    return client,constructor


def test_partial_rejection_counts_envelope(config,raw,smtp):
    client,_=smtp
    client.rcpt.side_effect=[(250,b'ok'),(550,b'no'),(250,b'ok')]
    result=mail.MailTransport(config).submit(raw,'abass@ceb.ie',['to@example.com','reject@example.com','bcc@example.com'])
    assert result.state=='partial'
    assert result.accepted==['to@example.com','bcc@example.com']
    assert list(result.rejected)==['reject@example.com']
    assert client.data.call_args.args[0]==raw


def test_timeout_uncertain_and_explicit_rejection_failed(config,raw,smtp):
    client,_=smtp
    client.data.side_effect=TimeoutError('reply lost')
    assert mail.MailTransport(config).submit(raw,'abass@ceb.ie',['to@example.com']).state=='uncertain'
    client.data.side_effect=smtplib.SMTPDataError(554,b'not accepted')
    result=mail.MailTransport(config).submit(raw,'abass@ceb.ie',['to@example.com'])
    assert result.state=='failed'
    assert result.accepted==[]


def test_quit_failure_does_not_undo_acceptance(config,raw,smtp):
    client,constructor=smtp
    client.quit.side_effect=TimeoutError()
    assert mail.MailTransport(config).submit(raw,'abass@ceb.ie',['to@example.com']).state=='accepted'
    ctx=constructor.call_args.kwargs['context']
    assert ctx.check_hostname
    assert ctx.verify_mode==ssl.CERT_REQUIRED


def test_allowlist_blocks_envelope_even_when_not_in_headers(config,raw,smtp):
    _,constructor=smtp
    config.update(mode='live_test',allowlist=['to@example.com'])
    result=mail.MailTransport(config).submit(raw,'abass@ceb.ie',['to@example.com','private@example.com'])
    assert result.state=='failed'
    constructor.assert_not_called()


def test_plaintext_keyring_forbidden(config,monkeypatch):
    backend=type('PlaintextKeyring',(),{'__module__':'keyrings.alt.file','set_password':MagicMock()})()
    monkeypatch.setattr(keyring,'get_keyring',lambda:backend)
    with pytest.raises(RuntimeError,match='secure'):
        mail.save_password(config,'fictional-secret')
    backend.set_password.assert_not_called()


@pytest.fixture
def imap(monkeypatch):
    client=MagicMock()
    client.select.return_value=('OK',[b'0'])
    client.uid.return_value=('OK',[b''])
    client.append.return_value=('OK',[b'appended'])
    monkeypatch.setattr(mail,'_open_imap',lambda c:client)
    return client


def found(client,message_id):
    def command(cmd,*args):
        if cmd=='SEARCH':
            return 'OK',[b'42']
        return 'OK',[(b'42 FETCH',f'Message-ID: {message_id}\r\n\r\n'.encode())]
    client.uid.side_effect=command


def test_exact_id_dedup(config,raw,imap):
    found(imap,'<test@ceb.ie>')
    assert mail.MailTransport(config).file_sent(raw,'<test@ceb.ie>')=='filed'
    imap.append.assert_not_called()
    found(imap,'<different-test@ceb.ie>')
    assert mail.MailTransport(config).file_sent(raw,'<test@ceb.ie>')=='filed'
    assert imap.append.call_count==1


def test_append_timeout_search_only_across_transport_restart(config,raw,imap):
    imap.append.side_effect=TimeoutError()
    assert mail.MailTransport(config).file_sent(raw,'<test@ceb.ie>')=='uncertain'
    assert mail.MailTransport(config).file_sent(raw,'<test@ceb.ie>',reconcile_only=True)=='uncertain'
    assert imap.append.call_count==1
    found(imap,'<test@ceb.ie>')
    assert mail.MailTransport(config).file_sent(raw,'<test@ceb.ie>',reconcile_only=True)=='filed'
    assert imap.append.call_count==1


def test_provider_policy_and_folder_discovery(config,raw,imap):
    config['sent_policy']='provider'
    assert mail.MailTransport(config).file_sent(raw,'<test@ceb.ie>')=='pending'
    imap.append.assert_not_called()
    imap.list.return_value=('OK',[b'(\\HasNoChildren \\Sent) "/" "Sent Items"',b'(\\Noselect) "/" "Archive"',b'(\\HasNoChildren) "/" "&ZeVnLIqe-"'])
    assert mail.discover_sent_folders(config)==['Sent Items','&ZeVnLIqe-']


def test_imap_verified_context(config,monkeypatch):
    client=MagicMock()
    client.login.return_value=('OK',[b'ok'])
    constructor=MagicMock(return_value=client)
    monkeypatch.setattr(mail,'_password',lambda c:'fictional-secret')
    monkeypatch.setattr(mail.imaplib,'IMAP4_SSL',constructor)
    mail._open_imap(config)
    ctx=constructor.call_args.kwargs['ssl_context']
    assert ctx.check_hostname and ctx.verify_mode==ssl.CERT_REQUIRED


def test_live_test_cannot_retain_real_address_in_headers(config,raw,smtp):
    _,constructor=smtp
    config.update(mode='live_test',allowlist=['dummy@example.com'])
    result=mail.MailTransport(config).submit(raw,'abass@ceb.ie',['dummy@example.com'])
    assert result.state=='failed'
    assert 'header recipient' in result.detail
    constructor.assert_not_called()


def test_changing_mailbox_never_reuses_previous_accounts_password(config,monkeypatch):
    previous=dict(config,username='previous@example.net')
    selected=dict(config,username='selected@example.net')
    old_key=mail._account(previous)
    store=MagicMock()
    store.get_password.side_effect=lambda service,account: 'fictional-old-secret' if account==old_key else None
    monkeypatch.setattr(mail,'_secure_backend',lambda:store)
    with pytest.raises(RuntimeError,match='Save this account password'):
        mail._password(selected)
    store.get_password.assert_called_once_with('CEB Emailer',mail._account(selected))


def test_connection_check_authenticates_and_lists_without_sending(config,monkeypatch):
    password=MagicMock(return_value='fictional-secret')
    smtp=MagicMock()
    smtp.ehlo.return_value=(250,b'hello')
    imap=MagicMock()
    imap.login.return_value=('OK',[b'logged in'])
    imap.list.return_value=('OK',[b'(\\HasNoChildren \\Sent) "/" "Sent Items"'])
    smtp_constructor=MagicMock(return_value=smtp)
    imap_constructor=MagicMock(return_value=imap)
    monkeypatch.setattr(mail,'_password',password)
    monkeypatch.setattr(mail.smtplib,'SMTP_SSL',smtp_constructor)
    monkeypatch.setattr(mail.imaplib,'IMAP4_SSL',imap_constructor)
    stages=[]
    result=mail.test_connections(config,progress=stages.append)
    assert result['ok'] and result['smtp'] and result['imap']
    assert result['folders']==['Sent Items']
    password.assert_called_once_with(config)
    smtp.login.assert_called_once_with(config['username'],'fictional-secret')
    imap.login.assert_called_once_with(config['username'],'fictional-secret')
    for constructor in (smtp_constructor,imap_constructor):
        assert constructor.call_args.kwargs['timeout']==12
    assert any('SMTP' in stage for stage in stages)
    assert any('IMAP' in stage for stage in stages)
    for method in ('mail','rcpt','data','sendmail','send_message'):
        getattr(smtp,method).assert_not_called()
    imap.append.assert_not_called()
    smtp.quit.assert_called_once()
    imap.logout.assert_called_once()


def test_connection_check_reports_smtp_failure_and_still_lists_folders(config,monkeypatch):
    monkeypatch.setattr(mail,'_password',lambda cfg:'fictional-secret')
    smtp=MagicMock(side_effect=smtplib.SMTPAuthenticationError(535,b'Login rejected'))
    imap=MagicMock()
    imap.list.return_value=('OK',[b'() "/" "Sent"'])
    monkeypatch.setattr(mail,'_open_smtp',smtp)
    monkeypatch.setattr(mail,'_open_imap',lambda cfg,**kwargs:imap)
    result=mail.test_connections(config)
    assert not result['ok'] and not result['smtp'] and result['imap']
    assert result['folders']==['Sent']
    assert 'Login rejected' in result['detail']
    imap.logout.assert_called_once()


def test_connection_check_reports_folder_list_failure(config,monkeypatch):
    monkeypatch.setattr(mail,'_password',lambda cfg:'fictional-secret')
    smtp,imap=MagicMock(),MagicMock()
    imap.list.return_value=('NO',[b'Unavailable'])
    monkeypatch.setattr(mail,'_open_smtp',lambda cfg,**kwargs:smtp)
    monkeypatch.setattr(mail,'_open_imap',lambda cfg,**kwargs:imap)
    result=mail.test_connections(config)
    assert result['smtp'] and not result['imap'] and not result['ok']
    assert 'folder list could not be read' in result['detail']
    assert result['folders']==[]
    imap.logout.assert_called_once()


def test_connection_check_missing_password_is_visible_without_network(config,monkeypatch):
    password=MagicMock(side_effect=RuntimeError('Save this account password in the secure store first.'))
    smtp,imap=MagicMock(),MagicMock()
    monkeypatch.setattr(mail,'_password',password)
    monkeypatch.setattr(mail,'_open_smtp',smtp)
    monkeypatch.setattr(mail,'_open_imap',imap)
    result=mail.test_connections(config)
    assert not result['ok'] and not result['smtp'] and not result['imap']
    assert 'Save this account password' in result['detail']
    smtp.assert_not_called()
    imap.assert_not_called()


def test_connection_check_uses_entered_password_without_touching_wallet(config,monkeypatch):
    stored=MagicMock(side_effect=AssertionError('The wallet must not be accessed'))
    smtp,imap=MagicMock(),MagicMock()
    imap.list.return_value=('OK',[b'() "/" "Sent"'])
    open_smtp,open_imap=MagicMock(return_value=smtp),MagicMock(return_value=imap)
    monkeypatch.setattr(mail,'_password',stored)
    monkeypatch.setattr(mail,'_open_smtp',open_smtp)
    monkeypatch.setattr(mail,'_open_imap',open_imap)
    assert mail.test_connections(config,password='fictional-entered-secret')['ok']
    stored.assert_not_called()
    for opener in (open_smtp,open_imap):
        assert opener.call_args.kwargs['password']=='fictional-entered-secret'
