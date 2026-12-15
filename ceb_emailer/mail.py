"""Direct authenticated SMTP/IMAP using verified TLS and native secure credentials."""
from __future__ import annotations

import imaplib
import re
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses


@dataclass
class Submission:
    state: str
    accepted: list[str]
    rejected: dict[str, str]
    detail: str


def _detail(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    return ' '.join(str(value).split())[:500]


def _secure_backend():
    import keyring
    backend = keyring.get_keyring()
    candidates = list(backend.backends) if backend.__class__.__module__ == 'keyring.backends.chainer' else [backend]
    allowed = {'win32': {'keyring.backends.Windows.WinVaultKeyring'}, 'darwin': {'keyring.backends.macOS.Keyring'}}.get(sys.platform, {'keyring.backends.SecretService.Keyring','keyring.backends.libsecret.Keyring'})
    for candidate in candidates:
        name = candidate.__class__.__module__ + '.' + candidate.__class__.__name__
        if name in allowed:
            return candidate
    raise RuntimeError('A native secure credential store is required. Plaintext credential files are not supported.')


def _account(config):
    return config['smtp_host'].strip().lower() + '|' + config['username'].strip()


def save_password(config, password):
    if not password:
        raise ValueError('Enter a nonempty password.')
    try:
        _secure_backend().set_password('CEB Emailer', _account(config), password)
    except Exception:
        raise RuntimeError('The native secure credential store is unavailable or locked. No password was saved.') from None


def _password(config):
    try:
        password = _secure_backend().get_password('CEB Emailer', _account(config))
    except Exception:
        raise RuntimeError('The native secure credential store is unavailable or locked.') from None
    if not password:
        raise RuntimeError('Save this account password in the secure store first.')
    return password


def _close_smtp(client):
    if client:
        try:
            client.quit()
        except Exception:
            try:
                client.close()
            except Exception:
                pass


def _close_imap(client):
    if client:
        try:
            client.logout()
        except Exception:
            try:
                client.shutdown()
            except Exception:
                pass


def _open_smtp(config, *, password=None, timeout=30):
    if password is None:
        password = _password(config)
    client = smtplib.SMTP_SSL(config['smtp_host'], int(config['smtp_port']), timeout=timeout, context=ssl.create_default_context())
    try:
        code, response = client.ehlo()
        if not 200 <= code < 300:
            raise smtplib.SMTPHeloError(code, response)
        client.login(config['username'], password)
        return client
    except Exception:
        _close_smtp(client)
        raise


def _open_imap(config, *, password=None, timeout=30):
    if password is None:
        password = _password(config)
    client = imaplib.IMAP4_SSL(config['imap_host'], int(config['imap_port']), timeout=timeout, ssl_context=ssl.create_default_context())
    try:
        status, _ = client.login(config['username'], password)
        if status != 'OK':
            raise RuntimeError('IMAP authentication was not accepted.')
        return client
    except Exception:
        _close_imap(client)
        raise


def _imap_quote(value):
    if any(c in value for c in '\r\n\x00'):
        raise ValueError('Invalid mailbox or search value.')
    raw = value.encode('utf-8', 'surrogateescape')
    return b'"' + raw.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'


def _folders(client):
    status, data = client.list()
    if status != 'OK':
        raise RuntimeError('The IMAP folder list could not be read.')
    result = []
    for item in data or []:
        line = item[0] if isinstance(item, tuple) else item
        if not isinstance(line, bytes):
            continue
        match = re.match(rb'^\((.*?)\)\s+(?:NIL|"(?:\\.|[^"])*")\s+(.+)$', line)
        if not match:
            continue
        flags, name = match.groups()
        if b'\\NOSELECT' in flags.upper().split():
            continue
        if isinstance(item, tuple):
            name = item[1]
        elif name.startswith(b'"') and name.endswith(b'"'):
            name = re.sub(rb'\\(["\\])', rb'\1', name[1:-1])
        elif name.startswith(b'{'):
            continue
        if isinstance(name, bytes):
            name = name.decode('utf-8', 'surrogateescape')
            if name not in result:
                result.append(name)
    return result


def discover_sent_folders(config):
    if config.get('mode', 'mock') == 'mock':
        return ['Mock Sent']
    client = None
    try:
        client = _open_imap(config)
        return _folders(client)
    finally:
        _close_imap(client)


def _smtp_raw(raw):
    message = BytesParser(policy=policy.SMTP).parsebytes(raw)
    changed = False
    for header in ('Bcc', 'Resent-Bcc'):
        if header in message:
            del message[header]
            changed = True
    return message.as_bytes(policy=policy.SMTP) if changed else raw


def _envelope(config, sender, recipients):
    from .service import valid_address
    if not valid_address(sender):
        raise ValueError('The envelope sender must be a bare email address.')
    unique = []
    for recipient in recipients:
        if not valid_address(recipient):
            raise ValueError('Every envelope recipient must be a valid bare address.')
        if recipient.casefold() not in {a.casefold() for a in unique}:
            unique.append(recipient)
    if not unique:
        raise ValueError('There are no envelope recipients.')
    if config.get('mode') not in ('mock', 'live_test', 'live'):
        raise ValueError('Invalid sending mode.')
    if config['mode'] == 'live_test':
        allowed = {str(a).strip().casefold() for a in config.get('allowlist', [])}
        blocked = [a for a in unique if a.casefold() not in allowed]
        if blocked:
            raise ValueError('Live test blocked recipients outside the allowlist: ' + ', '.join(blocked))
    return unique


def _has_message(client, folder, message_id):
    status, _ = client.select(_imap_quote(folder), readonly=True)
    if status != 'OK':
        raise RuntimeError('The configured Sent folder is not selectable.')
    status, data = client.uid('SEARCH', None, 'HEADER', 'Message-ID', _imap_quote(message_id))
    if status != 'OK':
        raise RuntimeError('The Sent folder could not be searched.')
    for identifier in b' '.join(x for x in (data or []) if isinstance(x, bytes)).split():
        status, headers = client.uid('FETCH', identifier, '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
        if status != 'OK':
            raise RuntimeError('A Sent search result could not be verified.')
        for item in headers or []:
            if isinstance(item, tuple) and isinstance(item[1], bytes):
                message = BytesParser(policy=policy.default).parsebytes(item[1])
                if any(str(v).strip() == message_id for v in message.get_all('Message-ID', [])):
                    return True
    return False


class MockTransport:
    def __init__(self, config):
        self.config = config
        self.submissions = []
        self.sent_ids = set()
        self.last_sent_detail = ''

    def submit(self, raw, envelope_from, recipients):
        try:
            recipients = _envelope(self.config, envelope_from, recipients)
        except ValueError as exc:
            return Submission('failed', [], {}, str(exc))
        self.submissions.append({'raw': raw, 'from': envelope_from, 'recipients': list(recipients)})
        return Submission('accepted', list(recipients), {}, 'Mock submission; no network used.')

    def file_sent(self, raw, message_id, *, reconcile_only=False):
        if self.config.get('sent_policy') == 'none':
            self.last_sent_detail = 'No mailbox copy requested; the message remains in Sending history.'
            return 'skipped'
        self.sent_ids.add(message_id)
        self.last_sent_detail = 'Mock Sent copy; no network used.'
        return 'filed'


class MailTransport:
    def __init__(self, config):
        self.config = config
        self.last_sent_detail = ''
        self._uncertain_sent = set()
        self._mock = MockTransport(config)

    def submit(self, raw, envelope_from, recipients):
        if self.config.get('mode', 'mock') == 'mock':
            return self._mock.submit(raw, envelope_from, recipients)
        client, stage, accepted, rejected = None, 'connect', [], {}
        try:
            recipients = _envelope(self.config, envelope_from, recipients)
            if _smtp_raw(raw) != raw:
                raise ValueError('The saved snapshot contains a Bcc header. Prepare a new review.')
            if self.config['mode'] == 'live_test':
                message = BytesParser(policy=policy.default).parsebytes(raw)
                headers = []
                for field in ('To', 'Cc', 'Bcc', 'Resent-To', 'Resent-Cc', 'Resent-Bcc'):
                    headers.extend(message.get_all(field, []))
                allowed = {a.casefold() for a in self.config.get('allowlist', [])}
                if any(address.casefold() not in allowed for _, address in getaddresses([str(h) for h in headers])):
                    raise ValueError('Live test blocked a header recipient outside the allowlist. Prepare a new review.')
            client = _open_smtp(self.config)
            code, response = client.mail(envelope_from)
            if not 200 <= code < 300:
                return Submission('failed', [], {}, 'MAIL rejected: ' + _detail(response))
            for recipient in recipients:
                code, response = client.rcpt(recipient)
                if 200 <= code < 300:
                    accepted.append(recipient)
                else:
                    rejected[recipient] = f'{code} {_detail(response)}'
            if not accepted:
                return Submission('failed', [], rejected, 'No envelope recipients were accepted.')
            stage = 'data'
            code, response = client.data(raw)
            if not 200 <= code < 300:
                rejected.update({a: f'{code} DATA rejected: {_detail(response)}' for a in accepted})
                return Submission('failed', [], rejected, f'DATA rejected: {code} {_detail(response)}')
            return Submission('partial' if rejected else 'accepted', accepted, rejected, f'SMTP accepted DATA: {code} {_detail(response)}')
        except smtplib.SMTPDataError as exc:
            rejected.update({a: f'{exc.smtp_code} DATA rejected: {_detail(exc.smtp_error)}' for a in accepted})
            return Submission('failed', [], rejected, f'DATA rejected: {exc.smtp_code} {_detail(exc.smtp_error)}')
        except Exception as exc:
            state = 'uncertain' if stage == 'data' else 'failed'
            # RCPT acceptance alone does not mean the message was accepted for delivery.
            detail = ('DATA outcome unknown; reconcile before resending. ' if state == 'uncertain' else '') + _detail(exc)
            return Submission(state, accepted if state == 'uncertain' else [], rejected, detail)
        finally:
            _close_smtp(client)

    def file_sent(self, raw, message_id, *, reconcile_only=False):
        if self.config.get('sent_policy') == 'none':
            self.last_sent_detail = 'No mailbox copy requested; the message remains in Sending history.'
            return 'skipped'
        if self.config.get('mode', 'mock') == 'mock':
            return self._mock.file_sent(raw, message_id, reconcile_only=reconcile_only)
        client, append_started = None, False
        reconcile_only = reconcile_only or message_id in self._uncertain_sent
        try:
            folder = self.config.get('sent_folder', '')
            sent_policy = self.config.get('sent_policy', 'append')
            if not folder or sent_policy not in ('append', 'provider'):
                raise ValueError('Configure the existing Sent folder and filing policy.')
            message = BytesParser(policy=policy.default).parsebytes(raw)
            if len(message.get_all('Message-ID', [])) != 1 or str(message['Message-ID']).strip() != message_id:
                raise ValueError('The saved Message-ID does not match.')
            client = _open_imap(self.config)
            if _has_message(client, folder, message_id):
                self._uncertain_sent.discard(message_id)
                self.last_sent_detail = 'The exact Message-ID exists in Sent.'
                return 'filed'
            if reconcile_only:
                self.last_sent_detail = 'An earlier APPEND outcome is unknown. Its Message-ID is not yet visible. Manual reconciliation is required.'
                return 'uncertain'
            if sent_policy == 'provider':
                self.last_sent_detail = 'Waiting for the provider Sent copy; no APPEND issued.'
                return 'pending'
            append_started = True
            status, response = client.append(_imap_quote(folder), '(\\Seen)', imaplib.Time2Internaldate(time.time()), raw)
            if status == 'OK':
                self.last_sent_detail = 'IMAP accepted the Sent copy.'
                return 'filed'
            self.last_sent_detail = 'IMAP rejected APPEND: ' + _detail(response)
            return 'pending'
        except Exception as exc:
            self.last_sent_detail = _detail(exc)
            if append_started or reconcile_only:
                self._uncertain_sent.add(message_id)
                return 'uncertain'
            return 'pending'
        finally:
            _close_imap(client)


def test_connections(config, *, progress=None, password=None):
    report = progress or (lambda stage: None)
    no_copy = config.get('sent_policy') == 'none'
    if config.get('mode', 'mock') == 'mock':
        report('Mock service check; no network used.')
        if no_copy:
            return {'ok': True, 'smtp': True, 'imap': None, 'imap_skipped': True, 'folders': [],
                    'detail': 'Mock mode; no network used. IMAP is not needed because no mailbox copy was requested.'}
        return {'ok': True, 'smtp': True, 'imap': True, 'folders': ['Mock Sent'], 'detail': 'Mock mode; no network used.'}
    result = {'ok': False, 'smtp': False, 'imap': False, 'folders': [], 'detail': ''}
    if no_copy:
        result.update(imap=None, imap_skipped=True)
    details, smtp, imap = [], None, None
    if password is None:
        report('Reading the saved mailbox password. Approve a desktop wallet prompt if one appears.')
        try:
            password = _password(config)
        except Exception as exc:
            result['detail'] = 'Cannot access this mailbox password: ' + _detail(exc)
            return result
    else:
        report('Using the password entered in this form. Save Settings after a successful test to store it securely.')
    try:
        report(f"Connecting to SMTP {config['smtp_host']}:{config['smtp_port']} and checking the login…")
        smtp = _open_smtp(config, password=password, timeout=12)
        result['smtp'] = True
        details.append('SMTP authentication succeeded.')
    except Exception as exc:
        details.append('SMTP: ' + _detail(exc))
    finally:
        _close_smtp(smtp)
    if no_copy:
        del password
        details.append('IMAP is not needed because no mailbox copy was requested.')
        result['ok'] = result['smtp']
        result['detail'] = ' '.join(details)
        return result
    try:
        report(f"Connecting to IMAP {config['imap_host']}:{config['imap_port']} and reading the folder list…")
        imap = _open_imap(config, password=password, timeout=12)
        result['folders'] = _folders(imap)
        result['imap'] = True
        details.append('IMAP authentication and folder listing succeeded.')
    except Exception as exc:
        details.append('IMAP: ' + _detail(exc))
    finally:
        _close_imap(imap)
    del password
    result['ok'] = result['smtp'] and result['imap']
    result['detail'] = ' '.join(details)
    return result
