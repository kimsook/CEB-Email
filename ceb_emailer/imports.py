"""Explicit column mapping for UTF-8 CSV and values-only Excel imports."""
from __future__ import annotations

import csv
import itertools
import re
from pathlib import Path

CONTACT_FIELDS = ('CustomerID','Name','Address1','Address2','Address3','Contact','To','SecondEmail','Cc','Bcc','Group','Active')


def _header_key(value):
    return re.sub(r'[^a-z0-9]', '', str(value).casefold())


def suggest_contact_mapping(headers):
    """Suggest known header aliases; the import preview still confirms the mapping."""
    aliases = {
        'CustomerID': ('CustomerID', 'A/C', 'Account', 'Account Code'),
        'Name': ('Name', 'Customer Name'),
        'Address1': ('Address1', 'Address 1'),
        'Address2': ('Address2', 'Address 2'),
        'Address3': ('Address3', 'Address 3'),
        'Contact': ('Contact', 'Contact Name'),
        'To': ('To', 'Email', 'E Mail'),
        'SecondEmail': ('SecondEmail', 'Second Email', '2nd E Mail', '2nd Email'),
        'Cc': ('Cc',), 'Bcc': ('Bcc',), 'Group': ('Group',), 'Active': ('Active',),
    }
    indexed = {}
    for header in headers:
        indexed.setdefault(_header_key(header), []).append(header)
    result = {}
    for field, names in aliases.items():
        matches = list(dict.fromkeys(header for name in names for header in indexed.get(_header_key(name), [])))
        if len(matches) == 1:
            result[field] = matches[0]
    return result


class TableRow(dict):
    def __init__(self, values, source_row):
        super().__init__(values)
        self.source_row = source_row


def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _table(values, *, first_row=1):
    iterator = iter(values)
    try:
        headers = [_text(v) for v in next(iterator)]
    except StopIteration:
        raise ValueError('The file is empty.') from None
    while headers and not headers[-1]:
        headers.pop()
    if not headers or any(not h for h in headers) or len(set(headers)) != len(headers):
        raise ValueError('The first row must contain unique, nonempty column headers.')
    rows = []
    for number, row in enumerate(iterator, first_row + 1):
        values = [_text(v) for v in row]
        if not any(values):
            continue
        if any(values[len(headers):]):
            raise ValueError(f'Row {number} contains values beyond the headers.')
        values = values[:len(headers)] + [''] * max(0, len(headers)-len(values))
        rows.append(TableRow(zip(headers, values), number))
    return headers, rows


def _xlsx_table(values):
    iterator = iter(values)
    prefix = []
    # Accounting exports may have a title/date preamble and sparse spacer columns.
    # Recognise their characteristic header instead of treating a title as data.
    for number, row in enumerate(iterator, 1):
        prefix.append(row)
        keys = {_header_key(value) for value in row if _text(value)}
        if {'ac', 'name', 'email'}.issubset(keys):
            indexes = [i for i, value in enumerate(row) if _text(value)]
            index_set = set(indexes)
            def projected():
                yield [row[i] for i in indexes]
                for source_row, values in enumerate(iterator, number + 1):
                    if any(_text(value) for i, value in enumerate(values) if i not in index_set):
                        raise ValueError(f'Row {source_row} contains data in an unlabelled report column.')
                    yield [values[i] if i < len(values) else '' for i in indexes]
            return _table(projected(), first_row=number)
        if number >= 32:
            break
    return _table(itertools.chain(prefix, iterator))


def read_table(path):
    path = Path(path)
    if path.suffix.lower() == '.csv':
        try:
            with path.open(encoding='utf-8-sig', newline='') as stream:
                return _table(csv.reader(stream, strict=True))
        except UnicodeDecodeError:
            raise ValueError('Save the spreadsheet as CSV UTF-8 and import it again.') from None
    if path.suffix.lower() == '.xlsx':
        from openpyxl import load_workbook
        workbook = load_workbook(path, read_only=True, data_only=False)
        try:
            def rows():
                for cells in workbook.active.iter_rows():
                    if any(c.data_type == 'f' for c in cells):
                        raise ValueError('Import values only. Replace spreadsheet formulas with their values first.')
                    values = []
                    for cell in cells:
                        value = cell.value
                        # Account references may be numeric cells displayed as 00001.
                        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer() and re.fullmatch(r'0+', cell.number_format or ''):
                            value = ('-' if value < 0 else '') + str(abs(int(value))).zfill(len(cell.number_format))
                        values.append(value)
                    yield values
            return _xlsx_table(rows())
        finally:
            workbook.close()
    raise ValueError('Choose an .xlsx or .csv file.')


def _prepare(rows, mapping, fields, required):
    rows = list(rows)
    issues = []
    if set(mapping) - set(fields):
        issues.append('The mapping includes unknown columns.')
    for field in required:
        if not mapping.get(field):
            issues.append(f'Map the {field} column explicitly.')
    for field, header in mapping.items():
        if header and rows and header not in rows[0]:
            issues.append(f'Mapped column {header} for {field} is missing.')
    if not rows:
        issues.append('There are no data rows.')
    return rows, issues


def _value(row, mapping, field):
    return _text(row.get(mapping.get(field), ''))


def map_contacts(rows, mapping):
    from .service import addresses, validate_recipients, validate_secondary_email
    rows, issues = _prepare(rows, mapping, CONTACT_FIELDS, ['CustomerID','Name','To'])
    if issues:
        return [], issues
    records, ids, owners = [], set(), {}
    for number, row in enumerate(rows, 2):
        number = getattr(row, 'source_row', number)
        try:
            cid, name = _value(row,mapping,'CustomerID'), _value(row,mapping,'Name')
            if not cid or not name:
                raise ValueError('CustomerID and Name are required.')
            if cid in ids:
                raise ValueError('Duplicate CustomerID: ' + cid)
            record = {'id':cid,'name':name,'to':addresses(_value(row,mapping,'To'))}
            for column, key in (('Address1','address1'),('Address2','address2'),('Address3','address3'),('Contact','contact'),('SecondEmail','second_email'),('Cc','cc'),('Bcc','bcc'),('Group','group')):
                if mapping.get(column):
                    value = _value(row,mapping,column)
                    record[key] = addresses(value) if key in ('second_email','cc','bcc') else value
            if mapping.get('Active'):
                active = _value(row,mapping,'Active').lower()
                if active not in ('','true','yes','y','1','active','false','no','n','0','inactive'):
                    raise ValueError('Active must be yes/no, true/false or 1/0.')
                record['active'] = active not in ('false','no','n','0','inactive')
            errors = validate_recipients(record) + validate_secondary_email(record)
            if errors:
                raise ValueError(' '.join(errors))
            ids.add(cid)
            records.append(record)
            for address in record['to']+record.get('cc',[])+record.get('bcc',[]):
                owners.setdefault(address,set()).add(cid)
        except ValueError as exc:
            issues.append(f'Row {number}: {exc}')
    for address, customers in owners.items():
        if len(customers)>1:
            issues.append(f'Warning: {address} is shared by customers {", ".join(sorted(customers))}; customer records stay separate.')
    return records, issues


def map_invoices(rows, mapping):
    rows, issues = _prepare(rows,mapping,['CustomerID','InvoiceNumber','PDFPath'],['CustomerID','InvoiceNumber','PDFPath'])
    if issues:
        return [], issues
    records, seen = [], set()
    for number, row in enumerate(rows, 2):
        number = getattr(row, 'source_row', number)
        cid, invoice, path = [_value(row,mapping,k) for k in ('CustomerID','InvoiceNumber','PDFPath')]
        key = (cid,invoice.casefold())
        if not all((cid,invoice,path)):
            issues.append(f'Row {number}: CustomerID, InvoiceNumber and PDFPath are required.')
        elif not path.lower().endswith('.pdf') or any(c in path for c in '\x00\r\n'):
            issues.append(f'Row {number}: PDFPath must reference a PDF file.')
        elif key in seen:
            issues.append(f'Row {number}: Duplicate invoice entry: {cid} / {invoice}.')
        else:
            records.append({'CustomerID':cid,'InvoiceNumber':invoice,'PDFPath':path})
            seen.add(key)
    return records, issues
