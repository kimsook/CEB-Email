"""Local monthly invoice discovery; scanning never changes PDFs or sends messages."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date
from pathlib import Path


FILENAME = re.compile(r'^(?P<company>.+?)[_\s]+(?P<date>\d{4}-\d{2}-\d{2})[_\s]+(?P<number>.+)$')


def normalise_company(value):
    value = unicodedata.normalize('NFKC', str(value)).casefold()
    # Apostrophes within names join the surrounding letters (Kenny's/Kennys).
    # Other punctuation still separates words, preserving name boundaries.
    value = re.sub(r"(?<=\w)['’‘ʼ](?=\w)", '', value)
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in value).split())


def invoice_details(invoice_date, invoice_number):
    value, number = str(invoice_date or '').strip(), str(invoice_number or '').strip()
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError('Not an ISO date')
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError('Enter the invoice date as YYYY-MM-DD using a valid calendar date.') from None
    if not number or any(ord(c) < 32 or ord(c) == 127 for c in number):
        raise ValueError('Enter an invoice number without control characters.')
    return {'invoice_date': parsed.isoformat(), 'month': parsed.isoformat()[:7], 'invoice_number': number}


def invoice_folder(folder):
    if not str(folder).strip():
        raise ValueError('Choose an invoice PDF folder first.')
    try:
        root = Path(folder).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise OSError('Not a directory')
    except (OSError, RuntimeError):
        raise ValueError('The invoice folder is unavailable. Choose a readable folder on this PC.') from None
    return root


def invoice_path(root, relative_path):
    value = str(relative_path)
    if not value or value in ('.', '..') or any(c in value for c in '/\\') or any(ord(c) < 32 or ord(c) == 127 for c in value) or Path(value).name != value or Path(value).suffix.casefold() != '.pdf':
        raise ValueError('Choose a top-level PDF from the selected invoice folder.')
    path = root / value
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError('The PDF must be a file inside the selected invoice folder.')
    except (OSError, RuntimeError):
        raise ValueError('The PDF is unavailable. Scan the invoice folder again.') from None
    return path


def fingerprint_invoice(root, relative_path):
    path = invoice_path(root, relative_path)
    try:
        before = path.stat()
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('The PDF changed while it was being read. Scan the folder again.')
        # Recheck containment in case a symlink was replaced during the read.
        invoice_path(root, relative_path)
    except OSError:
        raise ValueError('Cannot read this PDF. Check that it is available on this PC.') from None
    return {'sha256': digest.hexdigest(), 'size': after.st_size, 'mtime_ns': after.st_mtime_ns}


def parse_invoice_filename(filename):
    result = {'company': '', 'invoice_date': '', 'month': '', 'invoice_number': '', 'errors': []}
    if any(ord(c) < 32 or ord(c) == 127 for c in str(filename)):
        result['errors'].append('The filename contains an invalid character.')
        return result
    match = FILENAME.fullmatch(Path(filename).stem)
    if not match:
        result['errors'].append('Use a filename such as Company_2026-11-30_19565.pdf, or enter its invoice details manually.')
        return result
    result['company'] = match['company'].strip(' _')
    result['invoice_number'] = match['number'].strip()
    try:
        parsed = date.fromisoformat(match['date'])
        result['invoice_date'] = parsed.isoformat()
        result['month'] = parsed.isoformat()[:7]
    except ValueError:
        result['errors'].append('The date in this filename is invalid. Enter the correct invoice date.')
    if not result['company'] or not result['invoice_number']:
        result['errors'].append('The filename needs a company and invoice number.')
    return result


def scan_invoice_folder(folder, customers, assignments=None):
    """List top-level PDFs with exact, unambiguous account matches and file fingerprints.

    Saved assignments are scoped by the caller to this resolved folder, and each
    value must contain both customer_id and the PDF's sha256 to survive a rescan.
    """
    root = invoice_folder(folder)
    customers = list(customers)
    by_id = {str(customer['id']): customer for customer in customers}
    by_name = {}
    for customer in customers:
        key = normalise_company(customer.get('name', ''))
        if key:
            by_name.setdefault(key, []).append(customer)
    try:
        paths = sorted((p for p in root.iterdir() if p.suffix.casefold() == '.pdf' and not p.is_dir()), key=lambda p: (p.name.casefold(), p.name))
    except OSError:
        raise ValueError('Cannot list this invoice folder. Check access permissions.') from None
    entries = []
    for path in paths:
        entry = {'relative_path': path.name, 'filename': path.name, 'customer_id': '', 'match': 'unresolved',
                 'status': '', 'sha256': '', 'size': 0, 'mtime_ns': 0, 'warnings': []}
        entry.update(parse_invoice_filename(path.name))
        try:
            entry.update(fingerprint_invoice(root, path.name))
        except ValueError as exc:
            entry['errors'].append(str(exc))
            entry['status'] = 'PDF unavailable or outside the selected folder'
            entries.append(entry)
            continue
        saved = (assignments or {}).get(path.name)
        if isinstance(saved, dict) and saved.get('customer_id'):
            account = by_id.get(str(saved['customer_id']))
            if saved.get('sha256') != entry['sha256']:
                entry['match'] = 'changed'
                entry['status'] = 'PDF changed; choose its account again'
                entry['warnings'].append('The saved assignment belongs to an earlier version of this PDF.')
            elif account and account.get('active', True):
                entry['customer_id'] = str(account['id'])
                entry['match'] = 'manual'
                entry['status'] = 'Saved account assignment'
                if saved.get('invoice_date') is not None and saved.get('invoice_number') is not None:
                    try:
                        entry.update(invoice_details(saved['invoice_date'], saved['invoice_number']))
                        entry['errors'] = []
                    except ValueError as exc:
                        entry['errors'] = [str(exc)]
            else:
                entry['status'] = 'Saved account is missing or inactive; choose another'
        else:
            candidates = by_name.get(normalise_company(entry['company']), [])
            if len(candidates) == 1 and candidates[0].get('active', True):
                entry['customer_id'] = str(candidates[0]['id'])
                entry['match'] = 'exact'
                entry['status'] = 'Exact company name match'
            elif len(candidates) > 1:
                entry['status'] = 'Several accounts share this name; choose an account'
            elif candidates:
                entry['status'] = 'Matching account is inactive; choose an active account'
            else:
                entry['status'] = 'No exact company match; choose an account'
        if entry['errors']:
            entry['status'] = 'Invoice details need correction'
        entries.append(entry)
    return entries
