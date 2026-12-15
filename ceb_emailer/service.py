"""Application use cases. A review is an immutable RFC message snapshot, never a recipe."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, formataddr, getaddresses, make_msgid
from pathlib import Path
from zoneinfo import ZoneInfo

from pypdf import PdfReader

from .storage import Store, utc_now

ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}\Z")


def addresses(value):
    if isinstance(value, str):
        value = re.split(r'[;,]', value)
    return [str(a).strip().lower() for a in (value or []) if str(a).strip()]


def valid_address(value):
    return bool(ADDRESS.fullmatch(value)) and '..' not in value and not value.startswith('.') and '.@' not in value


def validate_secondary_email(customer):
    """Secondary contact details are stored separately and never used as recipients."""
    return [f'Invalid Second Email address: {address}' for address in customer.get('second_email', []) if not valid_address(address)]


def validate_recipients(customer):
    problems, seen = [], set()
    if not customer.get('to'):
        problems.append('At least one main recipient is required.')
    for role in ('to', 'cc', 'bcc'):
        for address in customer.get(role, []):
            if not valid_address(address):
                problems.append(f'Invalid {role.upper()} address: {address}')
            key = address.casefold()
            if key in seen:
                problems.append(f'{address} appears more than once for this customer. Keep it in one recipient field.')
            seen.add(key)
    return problems


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def dublin_time(value):
    """Reject non-existent or ambiguous wall times instead of silently shifting a schedule."""
    if isinstance(value, datetime):
        local = value
    else:
        try:
            local = datetime.fromisoformat(str(value))
        except ValueError:
            raise ValueError('Enter the schedule as YYYY-MM-DD HH:MM in Europe/Dublin.') from None
    if local.tzinfo is not None:
        return local.astimezone(timezone.utc)
    zone = ZoneInfo('Europe/Dublin')
    candidates = []
    for fold in (0, 1):
        candidate = local.replace(tzinfo=zone, fold=fold)
        back = candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if back == local and candidate.utcoffset() not in [c.utcoffset() for c in candidates]:
            candidates.append(candidate)
    if not candidates:
        raise ValueError('That time does not exist when the clocks change. Choose a different time.')
    if len(candidates) > 1:
        raise ValueError('That time occurs twice when the clocks change. Choose a time outside that hour.')
    return candidates[0].astimezone(timezone.utc)


class Service:
    def __init__(self, store: Store):
        self.store = store

    def customers(self):
        return self.store.list_customers()

    @staticmethod
    def _normalise_customer(customer, previous):
        customer = dict(customer)
        for key in ('id', 'name'):
            customer[key] = str(customer.get(key, '')).strip()
        if not customer['id'] or not customer['name']:
            raise ValueError('CustomerID and customer name are required.')
        if any(c in customer['id'] for c in '\r\n\x00'):
            raise ValueError('CustomerID contains an invalid character.')
        customer['group'] = str(customer.get('group', previous.get('group', '')) or '').strip()
        for key in ('address1', 'address2', 'address3', 'contact'):
            customer[key] = str(customer.get(key, previous.get(key, '')) or '').strip()
            if any(c in customer[key] for c in '\r\n\x00'):
                raise ValueError(f'{key.title()} must be a single line.')
        customer['second_email'] = addresses(customer.get('second_email', previous.get('second_email', [])))
        for key in ('dropbox_url', 'invoice_folder'):
            customer.pop(key, None)
        for role in ('to', 'cc', 'bcc'):
            customer[role] = addresses(customer.get(role, previous.get(role, [])))
        customer['active'] = bool(customer.get('active', previous.get('active', True)))
        problems = validate_recipients(customer) + validate_secondary_email(customer)
        if problems:
            raise ValueError('\n'.join(problems))
        return customer

    def validate_customer(self, customer):
        """Return the effective contact, including retained optional fields, without saving."""
        customer_id = str(customer.get('id', '')).strip()
        return self._normalise_customer(customer, self.store.get_customer(customer_id) or {})

    def preview_customers(self, customers):
        records, issues, seen = [], [], set()
        for customer in customers:
            customer_id = str(customer.get('id', '')).strip()
            try:
                if customer_id in seen:
                    raise ValueError('This A/C appears more than once in the import.')
                seen.add(customer_id)
                records.append(self.validate_customer(customer))
            except ValueError as exc:
                issues.append(f'A/C {customer_id or "(blank)"}: {exc}')
        return records, issues

    def save_customer(self, customer):
        return self.store.save_customer(self.validate_customer(customer))

    def import_customers(self, customers):
        """Validate the complete import against one saved snapshot, then commit it atomically."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            records, seen = [], set()
            for customer in customers:
                customer_id = str(customer.get('id', '')).strip()
                if customer_id in seen:
                    raise ValueError(f'A/C {customer_id}: this account appears more than once in the import.')
                seen.add(customer_id)
                previous = db.execute('SELECT data FROM customers WHERE id=?', (customer_id,)).fetchone()
                try:
                    records.append(self._normalise_customer(customer, json.loads(previous['data']) if previous else {}))
                except ValueError as exc:
                    raise ValueError(f'A/C {customer_id or "(blank)"}: {exc}') from None
            for record in records:
                db.execute('INSERT INTO customers VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                           (record['id'], json.dumps(record)))
        return records

    def templates(self):
        return self.store.list_templates()

    def invoice_usage(self, entries):
        """Find previous real submissions/queues containing these exact PDF bytes."""
        hashes = {entry.get('sha256') for entry in entries if entry.get('sha256')}
        if not hashes:
            return {}
        result = {}
        with self.store.connect() as db:
            rows = db.execute("""SELECT m.batch_id,m.customer_id,m.state,m.data,b.data AS batch_data
                FROM messages m JOIN batches b ON b.id=m.batch_id
                WHERE m.state IN ('queued','sending','accepted','partial','uncertain','overdue')
                ORDER BY b.created_at,m.rowid""")
            for row in rows:
                batch = json.loads(row['batch_data'])
                if batch['config'].get('mode') not in ('live', 'live_test'):
                    continue
                used = {attachment.get('sha256') for attachment in json.loads(row['data']).get('attachments', [])}
                for content_hash in hashes & used:
                    result.setdefault(content_hash, []).append({'batch_id': row['batch_id'], 'customer_id': row['customer_id'], 'state': row['state']})
        return result

    def delete_customer(self, customer_id):
        if not self.store.delete_customer(customer_id):
            raise ValueError('This customer no longer exists. Refresh the customer list.')

    def delete_template(self, template_id):
        if not self.store.delete_template(template_id):
            raise ValueError('This template no longer exists. Refresh the template list.')

    def save_template(self, template):
        data = {k: str(template.get(k, '')).strip() for k in ('id', 'name', 'subject', 'body')}
        data['id'] = data['id'] or uuid.uuid4().hex
        if not data['name'] or not data['subject'] or not data['body']:
            raise ValueError('Template name, subject and message are required.')
        if '\n' in data['subject'] or '\r' in data['subject']:
            raise ValueError('The subject must be one line.')
        return self.store.save_template(data)

    def settings(self):
        return self.store.settings()

    def save_settings(self, changes, *, confirm_sender=False):
        return self.store.save_settings(self._validated_settings(changes, confirm_sender=confirm_sender))

    def _validated_settings(self, changes, *, confirm_sender=False, require_delivery_setup=True):
        """Normalize current-account settings without changing storage or credentials."""
        current = self.settings()
        data = current | dict(changes)
        for field in ('from_address', 'reply_to', 'username', 'smtp_host', 'imap_host'):
            data[field] = str(data[field]).strip()
        for field in ('allowlist', 'authorised_from'):
            data[field] = addresses(data[field])
        account = (data['smtp_host'].casefold(), int(data['smtp_port']), data['username'])
        previous_account = (current['smtp_host'].strip().casefold(), int(current['smtp_port']), current['username'].strip())
        # A copied settings form must not transfer another mailbox's alias permissions.
        previous_permissions = set(addresses(current['authorised_from'])) if account == previous_account else set()
        permissions = set(data['authorised_from']) & previous_permissions
        mailbox = data['username'].lower()
        if valid_address(mailbox):
            permissions.add(mailbox)
        if confirm_sender:
            permissions.add(data['from_address'].lower())
        data['authorised_from'] = sorted(permissions)
        if data['mode'] not in ('mock', 'live_test', 'live'):
            raise ValueError('Select mock, live test or live mode.')
        if data['sent_policy'] not in ('append', 'provider', 'none'):
            raise ValueError('Select whether the app should save a mailbox Sent copy.')
        for address in data['authorised_from'] + data['allowlist'] + [data['from_address']]:
            if not valid_address(address):
                raise ValueError(f'Invalid account or allowlist address: {address}')
        if data['reply_to'] and not valid_address(data['reply_to']):
            raise ValueError('The Reply-To address is invalid.')
        if data['from_address'].lower() not in data['authorised_from']:
            raise ValueError('Use this mailbox\'s own email address as From, or confirm that this account is authorised to send as the selected alias.')
        if not data['username']:
            raise ValueError('The mailbox authentication username is required.')
        for field in ('smtp_host', 'imap_host', 'display_name', 'sent_folder', 'username'):
            if any(c in str(data[field]) for c in '\r\n\x00'):
                raise ValueError(f'Invalid character in {field}.')
        for key in ('smtp_port', 'imap_port'):
            data[key] = int(data[key])
            if not 1 <= data[key] <= 65535:
                raise ValueError('Ports must be between 1 and 65535.')
        for key in ('rate_seconds', 'max_attachment_mb', 'overdue_minutes'):
            data[key] = float(data[key])
            if not math.isfinite(data[key]) or data[key] < 0 or data[key] > 100000:
                raise ValueError(f'{key} is outside the supported range.')
        data['max_recipients'] = int(data['max_recipients'])
        if data['max_attachment_mb'] <= 0 or data['overdue_minutes'] <= 0 or data['max_recipients'] < 1:
            raise ValueError('Attachment, recipient and overdue limits must be greater than zero.')
        if require_delivery_setup and (setup_errors := self._sending_setup_errors(data)):
            raise ValueError('\n'.join(setup_errors))
        return data

    @staticmethod
    def _sending_setup_errors(config):
        """Inspect the frozen configuration, independently of today's saved account."""
        if config.get('mode') == 'mock':
            return []
        required = [('smtp_host', 'SMTP server')]
        if config.get('sent_policy', 'append') != 'none':
            required.extend([('imap_host', 'IMAP server'), ('sent_folder', 'existing Sent folder')])
        missing = [label for key, label in required
                   if not str(config.get(key) or '').strip()]
        if not missing:
            return []
        return ['Sending setup is incomplete: configure ' + ', '.join(missing) +
                ' in Settings, save, then prepare a new review.']

    @staticmethod
    def _personalise(text, customer, numbers):
        greeting_name = str(customer.get('contact') or '').strip() or customer['name']
        values = {'customer_name': customer['name'], 'CustomerName': customer['name'],
                  'greeting_name': greeting_name,
                  'customer_id': customer['id'], 'CustomerID': customer['id'],
                  'invoice_numbers': ', '.join(numbers)}
        def replace(match):
            name = match.group(1)
            if name not in values:
                raise ValueError(f'Unknown placeholder {{{name}}}. Use {{greeting_name}}, {{customer_name}}, {{customer_id}} or {{invoice_numbers}}.')
            return values[name]
        return re.sub(r'\{([A-Za-z_][A-Za-z_0-9]*)\}', replace, text)

    def prepare_invoice_folder_batch(self, folder, entries, subject, body, dummy=False, *, month, shared_paths=None, delivery_mode=None):
        """Prepare only the explicitly selected, unchanged monthly PDFs for normal review."""
        from .invoices import fingerprint_invoice, invoice_details, invoice_folder
        if not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])', str(month)):
            raise ValueError('Select the invoice month as YYYY-MM.')
        root = invoice_folder(folder)
        customers = {customer['id']: customer for customer in self.customers()}
        rows, selected, expected, seen, references, content_owners = [], [], {}, set(), set(), {}
        for entry in entries:
            relative = str(entry.get('relative_path', ''))
            if relative in seen:
                raise ValueError('The same PDF was selected more than once. Review the invoice list.')
            seen.add(relative)
            customer_id = str(entry.get('customer_id', ''))
            if customer_id not in customers or not customers[customer_id].get('active', True):
                raise ValueError(f'{relative}: choose an active account before issuing this invoice.')
            details = invoice_details(entry.get('invoice_date'), entry.get('invoice_number'))
            if details['month'] != month:
                raise ValueError(f'{relative}: this invoice is outside the selected month {month}.')
            reference = (customer_id, details['invoice_number'].casefold())
            if reference in references:
                raise ValueError(f'Duplicate invoice entry for A/C {customer_id}: {details["invoice_number"]}.')
            references.add(reference)
            current = fingerprint_invoice(root, relative)
            if not entry.get('sha256') or current['sha256'] != entry['sha256']:
                raise ValueError(f'{relative}: the PDF changed after scanning. Scan the folder and check its assignment again.')
            if current['sha256'] in content_owners:
                raise ValueError(f'The same PDF contents were selected more than once: {content_owners[current["sha256"]]} and {relative}. Check the source invoices and select one copy.')
            content_owners[current['sha256']] = relative
            path = (root / relative).resolve()
            expected[str(path)] = current['sha256']
            rows.append({'CustomerID': customer_id, 'InvoiceNumber': details['invoice_number'], 'PDFPath': relative})
            if customer_id not in selected:
                selected.append(customer_id)
        if not rows:
            raise ValueError('Select at least one assigned invoice from the selected month.')
        usage = self.invoice_usage([{'sha256': content_hash} for content_hash in content_owners])
        hashes_by_path = {relative: content_hash for content_hash, relative in content_owners.items()}
        warnings = {}
        for row in rows:
            content_hash = hashes_by_path[row['PDFPath']]
            for previous in usage.get(content_hash, []):
                warning = (f'{row["PDFPath"]} was already included in real batch {previous["batch_id"]} '
                           f'({previous["state"]}) for A/C {previous["customer_id"]}. '
                           'Check that this is an intentional repeat before approving.')
                warnings.setdefault(row['CustomerID'], []).append(warning)
        return self.prepare_batch(selected, subject, body, shared_paths, rows, root, dummy,
                                  delivery_mode=delivery_mode,
                                  _invoice_expectations=expected, _invoice_warnings=warnings)

    def prepare_batch(self, customer_ids, subject, body, shared_paths=None, invoice_rows=None, invoice_root=None, dummy=False, *, delivery_mode=None, _invoice_expectations=None, _invoice_warnings=None):
        config = self.settings()
        if delivery_mode is not None:
            config['mode'] = delivery_mode
        # A new GUI review can be checked before mailbox setup is complete. Its
        # exact missing setup is visible and approval still refuses to queue it.
        config = self._validated_settings(config, require_delivery_setup=delivery_mode is None)
        setup_errors = self._sending_setup_errors(config)
        if not subject.strip() or not body.strip():
            raise ValueError('Enter a subject and message before preparing a review.')
        if '\r' in subject or '\n' in subject:
            raise ValueError('The subject must be one line.')
        selected = list(dict.fromkeys(customer_ids))
        customers = {c['id']: c for c in self.customers()}
        if not selected:
            raise ValueError('Select at least one active customer.')
        for cid in selected:
            if cid not in customers or not customers[cid]['active']:
                raise ValueError(f'Customer {cid} is missing or inactive. Review your selection.')
        invoice = invoice_rows is not None
        mapped = {cid: [] for cid in selected}
        seen_numbers, seen_files = set(), set()
        root = Path(invoice_root).expanduser().resolve() if invoice_root else None
        if invoice and (root is None or not root.is_dir()):
            raise ValueError('Select the invoice folder first.')
        for row in invoice_rows or []:
            cid = str(row.get('CustomerID', row.get('customer_id', ''))).strip()
            number = str(row.get('InvoiceNumber', row.get('invoice_number', ''))).strip()
            source = str(row.get('PDFPath', row.get('pdf_path', ''))).strip()
            if cid not in customers:
                raise ValueError(f'Invoice {number or "(no number)"}: CustomerID {cid!r} has no saved customer.')
            if not number or not source:
                raise ValueError('Every invoice row needs CustomerID, InvoiceNumber and PDFPath.')
            key = (cid, number.casefold())
            if key in seen_numbers:
                raise ValueError(f'Duplicate invoice entry: {cid}, {number}.')
            seen_numbers.add(key)
            path = Path(source).expanduser()
            path = (root / path).resolve() if not path.is_absolute() else path.resolve()
            if not path.is_relative_to(root):
                raise ValueError(f'Invoice {number}: the PDF must be inside the selected invoice folder.')
            if path in seen_files:
                raise ValueError(f'The same PDF is mapped more than once: {path.name}. Review the mapping.')
            seen_files.add(path)
            if path.suffix.lower() != '.pdf':
                raise ValueError(f'Invoice {number} must reference a PDF file.')
            if cid in mapped:
                mapped[cid].append((number, path))
        if invoice:
            for cid in selected:
                if not mapped[cid]:
                    raise ValueError(f'{customers[cid]["name"]} has no mapped invoices. Remove this customer or correct the mapping.')
        owners = {}
        for cid in selected:
            for role in ('to', 'cc', 'bcc'):
                for address in customers[cid][role]:
                    owners.setdefault(address.lower(), []).append(cid)
        shared = []
        for value in shared_paths or []:
            path = Path(value).expanduser().resolve()
            shared.append((path, self._read_attachment(path, config)))
        created, batch_id = utc_now(), 'CEB-' + uuid.uuid4().hex[:12].upper()
        snapshots = []
        for cid in selected:
            customer = customers[cid]
            problems = validate_recipients(customer)
            if problems:
                raise ValueError(customer['name'] + ': ' + '\n'.join(problems))
            recipients = customer['to'] + customer['cc'] + customer['bcc']
            if len(recipients) > config['max_recipients']:
                raise ValueError(f'{customer["name"]} exceeds the recipient limit (including Cc and Bcc).')
            if config['mode'] == 'live_test':
                if not dummy:
                    raise ValueError('Live test mode only accepts a batch explicitly marked as a dummy test.')
                if not set(recipients).issubset(set(config['allowlist'])):
                    raise ValueError(f'{customer["name"]}: every To, Cc and Bcc address must be in the live test allowlist.')
            files = list(shared)
            for _, path in mapped[cid]:
                content = self._read_attachment(path, config)
                if _invoice_expectations is not None and hashlib.sha256(content).hexdigest() != _invoice_expectations.get(str(path)):
                    raise ValueError(f'{path.name}: the PDF changed after scanning. Scan the folder and check its assignment again.')
                files.append((path, content))
            if len({p.name.casefold() for p, _ in files}) != len(files):
                raise ValueError(f'{customer["name"]}: attachment filenames must be distinct.')
            if sum(len(content) for _, content in files) > config['max_attachment_mb'] * 1024 * 1024:
                raise ValueError(f'{customer["name"]}: total attachment size exceeds the configured limit.')
            numbers = [number for number, _ in mapped[cid]]
            personalised_subject = self._personalise(subject.strip(), customer, numbers)
            text = self._personalise(body.strip(), customer, numbers)
            if config['signature'].strip():
                text += '\n\n' + self._personalise(config['signature'].strip(), customer, numbers)
            msg = EmailMessage(policy=policy.SMTP)
            msg['From'] = formataddr((config['display_name'], config['from_address']))
            msg['To'] = ', '.join(customer['to'])
            if customer['cc']:
                msg['Cc'] = ', '.join(customer['cc'])
            if config['reply_to']:
                msg['Reply-To'] = config['reply_to']
            msg['Subject'] = personalised_subject
            msg['Date'] = format_datetime(datetime.fromisoformat(created))
            msg['Message-ID'] = make_msgid(domain=config['from_address'].split('@')[1])
            msg['X-CEB-Batch-ID'] = batch_id
            msg.set_content(text)
            attachments = []
            for path, content in files:
                mime = ('application', 'pdf') if path.suffix.lower() == '.pdf' else ('application', 'octet-stream')
                msg.add_attachment(content, maintype=mime[0], subtype=mime[1], filename=path.name)
                attachments.append({'name': path.name, 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()})
            raw = msg.as_bytes()
            data = {'id': uuid.uuid4().hex, 'batch_id': batch_id, 'customer_id': cid,
                    'customer_name': customer['name'], 'from_address': config['from_address'],
                    'to': customer['to'], 'cc': customer['cc'], 'bcc': customer['bcc'],
                    'reply_to': config['reply_to'], 'subject': personalised_subject, 'body': text,
                    'invoice_numbers': numbers, 'attachments': attachments, 'message_id': str(msg['Message-ID']),
                    'raw_sha256': hashlib.sha256(raw).hexdigest(), 'errors': list(setup_errors),
                    'warnings': ['SMTP acceptance does not confirm inbox delivery or reading.']}
            data['warnings'].extend((_invoice_warnings or {}).get(cid, []))
            for address in recipients:
                if len(owners[address.lower()]) > 1:
                    data['warnings'].append(f'Shared recipient {address} also belongs to another selected customer. These emails and invoices stay separate.')
            snapshots.append((data, raw))
        manifest = {'id': batch_id, 'created_at': created, 'kind': 'invoice' if invoice else 'update',
                    'config': config, 'dummy': bool(dummy), 'messages': [d for d, _ in snapshots]}
        if invoice:
            manifest['invoice_source'] = 'shared_folder'
        review_digest = digest(manifest)
        manifest['review_digest'] = review_digest
        # All files are read and validated before the transaction. SQLite holds the exact RFC bytes.
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO batches VALUES(?,?,?,?,?)', (batch_id, json.dumps(manifest), 'review', None, created))
            for data, raw in snapshots:
                db.execute('INSERT INTO messages(id,batch_id,customer_id,data,raw,state,sent_state,due_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
                           (data['id'], batch_id, data['customer_id'], json.dumps(data), raw, 'review',
                            'skipped' if config['sent_policy'] == 'none' else 'none', None, created))
        return self.get_batch(batch_id)

    @staticmethod
    def _read_attachment(path, config):
        try:
            if path.stat().st_size > config['max_attachment_mb'] * 1024 * 1024:
                raise ValueError(f'{path.name} exceeds the attachment size limit.')
            content = path.read_bytes()
        except OSError:
            raise ValueError(f'Cannot read {path.name}. Check that the file exists and is readable on this PC.') from None
        if not content:
            raise ValueError(f'{path.name} is empty.')
        if path.suffix.lower() == '.pdf':
            try:
                reader = PdfReader(io.BytesIO(content), strict=True)
                if reader.is_encrypted or not reader.pages:
                    raise ValueError('Encrypted or empty PDF')
            except Exception:
                raise ValueError(f'{path.name} is not a readable, unencrypted PDF. Download or replace it before review.') from None
        return content

    def get_batch(self, batch_id):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
            if not row:
                raise ValueError('This batch could not be found.')
            batch = json.loads(row['data'])
            batch.update(status=row['status'], due_at=row['due_at'], messages=[])
            batch['approvals'] = [dict(a) for a in db.execute('SELECT approved_at,due_at,review_digest,action FROM approvals WHERE batch_id=? ORDER BY id', (batch_id,))]
            for msg in db.execute('SELECT data,state,sent_state,result,updated_at FROM messages WHERE batch_id=? ORDER BY rowid', (batch_id,)):
                data = json.loads(msg['data'])
                data.update(state=msg['state'], sent_state=msg['sent_state'], result=json.loads(msg['result']), updated_at=msg['updated_at'])
                batch['messages'].append(data)
        return batch

    def list_batches(self):
        with self.store.connect() as db:
            ids = [row['id'] for row in db.execute('SELECT id FROM batches ORDER BY created_at DESC')]
        return [self.get_batch(bid) for bid in ids]

    def batch_summaries(self):
        """List queue rows without loading every immutable message manifest."""
        with self.store.connect() as db:
            return [dict(row) for row in db.execute('''
                SELECT b.id,b.status,b.due_at,b.created_at,
                    json_extract(b.data,'$.kind') AS kind,
                    json_extract(b.data,'$.config.mode') AS mode,
                    COUNT(m.id) AS message_count,
                    SUM(CASE WHEN m.state IN ('review','queued','overdue') THEN 1 ELSE 0 END) AS pending_count
                FROM batches b LEFT JOIN messages m ON m.batch_id=b.id
                GROUP BY b.id
                ORDER BY b.created_at DESC,b.id DESC
            ''')]

    def _verify_review(self, db, batch_id, review_digest):
        row = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
        if not row:
            raise ValueError('This batch could not be found.')
        manifest = json.loads(row['data'])
        expected = manifest.pop('review_digest')
        if expected != review_digest or digest(manifest) != expected:
            raise ValueError('The review has changed. Prepare and review a new batch.')
        rows = list(db.execute('SELECT * FROM messages WHERE batch_id=? ORDER BY rowid', (batch_id,)))
        if [json.loads(r['data']) for r in rows] != manifest['messages']:
            raise ValueError('Approved message details have changed. Prepare a new review.')
        for message in rows:
            if hashlib.sha256(message['raw']).hexdigest() != json.loads(message['data'])['raw_sha256']:
                raise ValueError('A saved attachment or message has changed. Prepare a new review.')
        return row, rows

    @staticmethod
    def _snapshot_content_errors(raw, data):
        """Check only saved RFC/PDF copies; never reopen mutable source files."""
        problems = []
        message = BytesParser(policy=policy.default).parsebytes(raw)
        if any(part.defects for part in message.walk()):
            problems.append('The saved email has malformed MIME content.')
        for field, expected in (('From', [data['from_address']]), ('To', data['to']),
                                ('Cc', data['cc']), ('Reply-To', [data['reply_to']] if data.get('reply_to') else [])):
            actual = [address.casefold() for _, address in getaddresses([str(value) for value in message.get_all(field, [])])]
            if actual != [address.casefold() for address in expected]:
                problems.append(f'The saved {field} header differs from the review.')
        if any(message.get_all(field) for field in ('Bcc', 'Resent-To', 'Resent-Cc', 'Resent-Bcc')):
            problems.append('The saved email contains an unexpected recipient header.')
        for field, expected in (('Subject', data['subject']), ('Message-ID', data['message_id']),
                                ('X-CEB-Batch-ID', data['batch_id'])):
            if len(message.get_all(field, [])) != 1 or str(message.get(field, '')) != expected:
                problems.append(f'The saved {field} header differs from the review.')
        body = message.get_body(preferencelist=('plain',))
        expected_body = data['body'].replace('\r\n', '\n')
        if not expected_body.endswith('\n'):
            expected_body += '\n'
        if body is None or body.get_content().replace('\r\n', '\n') != expected_body:
            problems.append('The saved message body differs from the review.')
        attachments = list(message.iter_attachments())
        if len(attachments) != len(data['attachments']):
            problems.append('The saved attachment count differs from the review.')
        for part, expected in zip(attachments, data['attachments']):
            content = part.get_payload(decode=True)
            if (not isinstance(content, bytes) or part.get_filename() != expected['name']
                    or len(content) != expected['size']
                    or hashlib.sha256(content).hexdigest() != expected['sha256']):
                problems.append(f'{expected["name"]}: the saved attachment differs from the review.')
                continue
            if expected['name'].lower().endswith('.pdf'):
                try:
                    reader = PdfReader(io.BytesIO(content), strict=True)
                    if reader.is_encrypted or not reader.pages:
                        raise ValueError('Encrypted or empty PDF')
                except Exception:
                    problems.append(f'{expected["name"]}: the saved PDF is not readable and unencrypted.')
        return problems

    def check_batch(self, batch_id, review_digest):
        """Run a local, read-only preflight of every frozen message in a review.

        This intentionally has no transport, password, queue or approval path.
        It cannot establish that a recipient mailbox exists or accepts mail.
        """
        from .delivery import _validate
        report = {'ok': False, 'errors': [], 'warnings': [], 'messages': [],
                  'message_count': 0, 'recipient_count': 0, 'unique_recipient_count': 0,
                  'attachment_count': 0, 'checked_messages': 0,
                  'detail': 'Local checks only. No emails were sent or queued. Mailbox existence, inbox delivery and access were not tested.'}
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
            if not row:
                raise ValueError('This batch could not be found.')
            rows = list(db.execute('SELECT * FROM messages WHERE batch_id=? ORDER BY rowid', (batch_id,)))
            try:
                self._verify_review(db, batch_id, review_digest)
            except (ValueError, KeyError, TypeError) as exc:
                report['errors'].append(str(exc))
        report['message_count'] = len(rows)
        unique_recipients = set()
        try:
            config = json.loads(row['data'])['config']
            report['errors'].extend(self._sending_setup_errors(config))
        except (ValueError, KeyError, TypeError):
            report['errors'].append('The saved sending configuration could not be checked.')
        if not rows:
            report['errors'].append('The batch contains no saved messages.')
        for message in rows:
            item = {'id': message['id'], 'customer_name': '', 'errors': [], 'warnings': []}
            try:
                data = json.loads(message['data'])
                item['customer_name'] = data['customer_name']
                recipients = data['to'] + data['cc'] + data['bcc']
                report['recipient_count'] += len(recipients)
                unique_recipients.update(address.casefold() for address in recipients)
                report['attachment_count'] += len(data['attachments'])
                item['errors'].extend(data.get('errors', []))
                item['warnings'].extend(data.get('warnings', []))
                _validate(dict(message, batch_data=row['data']))
            except (ValueError, KeyError, TypeError) as exc:
                item['errors'].append(str(exc))
            try:
                item['errors'].extend(self._snapshot_content_errors(message['raw'], json.loads(message['data'])))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                item['errors'].append('The saved message content could not be checked: ' + str(exc))
            item['errors'] = list(dict.fromkeys(item['errors']))
            report['messages'].append(item)
            label = item['customer_name'] or item['id']
            report['errors'].extend(label + ': ' + issue for issue in item['errors'])
            report['warnings'].extend(item['warnings'])
            report['checked_messages'] += 1
        report['unique_recipient_count'] = len(unique_recipients)
        report['errors'] = list(dict.fromkeys(report['errors']))
        report['warnings'] = list(dict.fromkeys(report['warnings']))
        report['ok'] = not report['errors']
        return report

    def _guard_sending_approval(self, row, messages):
        from .delivery import _validate
        errors = self._sending_setup_errors(json.loads(row['data'])['config'])
        for message in messages:
            data = json.loads(message['data'])
            errors.extend(data.get('errors', []))
            _validate(dict(message, batch_data=row['data']))
        if errors:
            raise ValueError('This batch needs corrections before sending:\n' + '\n'.join(dict.fromkeys(errors)))

    def approve_batch(self, batch_id, review_digest, schedule_local=None):
        due = dublin_time(schedule_local) if schedule_local else datetime.now(timezone.utc)
        if schedule_local and due <= datetime.now(timezone.utc):
            raise ValueError('Choose a future date and time in Europe/Dublin.')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row, messages = self._verify_review(db, batch_id, review_digest)
            if row['status'] != 'review' or any(m['state'] != 'review' for m in messages):
                raise ValueError('This batch has already been approved or processed. No duplicate approval was made.')
            self._guard_sending_approval(row, messages)
            db.execute('UPDATE batches SET status=?,due_at=? WHERE id=?', ('scheduled' if schedule_local else 'queued', due.isoformat(), batch_id))
            db.execute("UPDATE messages SET state='queued',due_at=?,updated_at=? WHERE batch_id=?", (due.isoformat(), utc_now(), batch_id))
            db.execute('INSERT INTO approvals(batch_id,approved_at,due_at,review_digest,action) VALUES(?,?,?,?,?)', (batch_id, utc_now(), due.isoformat(), review_digest, 'schedule' if schedule_local else 'send_now'))
        return self.get_batch(batch_id)

    def reapprove_overdue(self, batch_id, review_digest):
        now = utc_now()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row, messages = self._verify_review(db, batch_id, review_digest)
            if row['status'] != 'overdue' or not any(m['state'] == 'overdue' for m in messages):
                raise ValueError('Only a batch held as overdue can be approved again here.')
            self._guard_sending_approval(row, messages)
            db.execute("UPDATE messages SET state='queued',due_at=?,updated_at=? WHERE batch_id=? AND state='overdue'", (now, now, batch_id))
            db.execute("UPDATE batches SET status='queued',due_at=? WHERE id=?", (now, batch_id))
            db.execute('INSERT INTO approvals(batch_id,approved_at,due_at,review_digest,action) VALUES(?,?,?,?,?)', (batch_id, now, now, review_digest, 'reapprove_overdue'))
        return self.get_batch(batch_id)

    def cancel_batch(self, batch_id):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM batches WHERE id=?', (batch_id,)).fetchone():
                raise ValueError('This batch could not be found.')
            changed = db.execute("UPDATE messages SET state='cancelled',updated_at=? WHERE batch_id=? AND state IN ('review','queued','overdue')", (utc_now(), batch_id)).rowcount
            # A committed submission can still finish. Cancel only the messages
            # the worker has not claimed, and preserve its results and Sent filing.
            if changed:
                db.execute("UPDATE batches SET status='cancelled' WHERE id=?", (batch_id,))
        return self.get_batch(batch_id)

    @staticmethod
    def _history_item(row):
        item = json.loads(row['data'])
        item.update(state=row['state'], sent_state=row['sent_state'],
                    result=json.loads(row['result']), updated_at=row['updated_at'],
                    batch_id=row['batch_id'], mode=row['mode'], created_at=row['created_at'])
        return item

    @staticmethod
    def _history_dates(start_date, end_date):
        def parse(value):
            if value is None:
                return None
            if isinstance(value, datetime):
                raise ValueError('Choose history dates as YYYY-MM-DD.')
            if isinstance(value, date):
                return value
            try:
                return date.fromisoformat(str(value))
            except ValueError:
                raise ValueError('Choose history dates as YYYY-MM-DD.') from None

        start, end = parse(start_date), parse(end_date)
        if start is not None and end is not None and end < start:
            raise ValueError('The history end date must be on or after the start date.')
        zone = ZoneInfo('Europe/Dublin')

        def midnight(day):
            # UTC bounds retain whole seconds, so rows stored with or without
            # fractional seconds compare correctly at the midnight boundary.
            return datetime.combine(day, datetime.min.time(), zone).astimezone(timezone.utc).isoformat()

        try:
            return midnight(start) if start else None, midnight(end + timedelta(days=1)) if end else None
        except OverflowError:
            raise ValueError('Choose a history end date before 9999-12-31.') from None

    def _history_filter(self, db, search, start_date, end_date):
        start, end = self._history_dates(start_date, end_date)
        clauses, params = [], []
        if start is not None:
            clauses.append('m.updated_at>=?')
            params.append(start)
        if end is not None:
            clauses.append('m.updated_at<?')
            params.append(end)
        term = str(search or '').casefold()
        if term:
            # Python casefold preserves the existing literal Unicode search,
            # including % and _, without SQL LIKE wildcard interpretation.
            fields = ('data', 'state', 'sent_state', 'result', 'updated_at', 'batch_id', 'mode', 'created_at')

            def matches(*values):
                item = self._history_item(dict(zip(fields, values)))
                return int(term in json.dumps(item, ensure_ascii=False).casefold())

            db.create_function('_ceb_history_matches', len(fields), matches)
            clauses.append("_ceb_history_matches(m.data,m.state,m.sent_state,m.result,m.updated_at,m.batch_id,json_extract(b.data,'$.config.mode'),b.created_at)=1")
        return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', params

    @staticmethod
    def _history_select():
        # Deliberately omit raw RFC/PDF bytes and the complete batch manifest.
        return '''SELECT m.data,m.state,m.sent_state,m.result,m.updated_at,m.batch_id,
            b.created_at,json_extract(b.data,'$.config.mode') AS mode
            FROM messages m JOIN batches b ON b.id=m.batch_id'''

    def history_page(self, search='', *, start_date=None, end_date=None, limit=50, offset=0):
        """Return one metadata page, filtered by inclusive Dublin update dates."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('History page size must be between 1 and 1000.')
        if type(offset) is not int or offset < 0:
            raise ValueError('History page offset must be zero or greater.')
        with self.store.connect() as db:
            db.execute('BEGIN')
            where, params = self._history_filter(db, search, start_date, end_date)
            total = db.execute('SELECT COUNT(*) FROM messages m JOIN batches b ON b.id=m.batch_id' + where, params).fetchone()[0]
            rows = db.execute(self._history_select() + where + ' ORDER BY m.updated_at DESC,m.id DESC LIMIT ? OFFSET ?',
                              (*params, limit, offset))
            items = [self._history_item(row) for row in rows]
        return {'items': items, 'total': total, 'limit': limit, 'offset': offset,
                'has_next': offset + len(items) < total}

    def _iter_history(self, search='', *, start_date=None, end_date=None):
        with self.store.connect() as db:
            db.execute('BEGIN')
            where, params = self._history_filter(db, search, start_date, end_date)
            rows = db.execute(self._history_select() + where + ' ORDER BY m.updated_at DESC,m.id DESC', params)
            for row in rows:
                yield self._history_item(row)

    def history(self, search=''):
        return list(self._iter_history(search))

    def export_history(self, path, search='', *, start_date=None, end_date=None):
        fields = ['batch_id','customer_id','customer_name','mode','message_id','from_address','to','cc','bcc','subject','attachments','created_at','updated_at','state','sent_state','result']
        self._history_dates(start_date, end_date)
        with Path(path).open('w', newline='', encoding='utf-8-sig') as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            for item in self._iter_history(search, start_date=start_date, end_date=end_date):
                row = {k: item.get(k, '') for k in fields}
                for key in ('to','cc','bcc'):
                    row[key] = '; '.join(row[key])
                row['attachments'] = '; '.join(a['name'] for a in row['attachments'])
                row['result'] = json.dumps(row['result'], ensure_ascii=False)
                # Avoid spreadsheet formula execution when opening exported user-authored text.
                writer.writerow({k: "'" + v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for k,v in row.items()})

    def attachment_path(self, message_id, index):
        with self.store.connect() as db:
            row = db.execute('SELECT raw,data FROM messages WHERE id=?', (message_id,)).fetchone()
        if not row:
            raise ValueError('The saved message could not be found.')
        data = json.loads(row['data'])
        parts = list(BytesParser(policy=policy.default).parsebytes(row['raw']).iter_attachments())
        if index < 0 or index >= len(parts):
            raise ValueError('The attachment could not be found.')
        content = parts[index].get_payload(decode=True)
        info = data['attachments'][index]
        if hashlib.sha256(content).hexdigest() != info['sha256']:
            raise ValueError('The saved attachment failed its integrity check.')
        target = self.store.root / 'preview' / message_id / Path(info['name']).name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def seed_demo(self):
        for customer in [
            dict(id='DEMO-001',name='Harbour Arts (fictional)',to=['harbour@example.com'],cc=['books@example.com','accounts@example.com'],bcc=[],group='Demo',active=True),
            dict(id='DEMO-002',name='Orchard Theatre (fictional)',to=['orchard@example.com'],cc=['books@example.com'],bcc=[],group='Demo',active=True),
            dict(id='DEMO-003',name='Lighthouse Events (fictional)',to=['events@example.com'],cc=[],bcc=[],group='Demo',active=True),
        ]:
            if not any(c['id'] == customer['id'] for c in self.customers()):
                self.save_customer(customer)
        if not any(t['id'] == 'demo-update' for t in self.templates()):
            self.save_template(dict(id='demo-update',name='Business update',subject='An update from CEB',body='Hello {greeting_name},\n\nHere is the latest service update from CEB.\n\nThank you for your continued business.'))
        if not any(t['id'] == 'demo-invoices' for t in self.templates()):
            self.save_template(dict(id='demo-invoices',name='Invoices',subject='Your CEB invoices: {invoice_numbers}',body='Hello {greeting_name},\n\nPlease find your invoices attached: {invoice_numbers}.\n\nIf you have any questions, please reply to this email.'))
