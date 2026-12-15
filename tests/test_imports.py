from pathlib import Path
import pytest
from openpyxl import Workbook
from ceb_emailer.imports import map_contacts,map_invoices,read_table,suggest_contact_mapping

EXAMPLES=Path(__file__).parents[1]/'examples'


@pytest.mark.parametrize('suffix',['csv','xlsx'])
def test_examples_and_shared_bookkeepers(suffix):
    headers,rows=read_table(EXAMPLES/('contacts.'+suffix))
    records,issues=map_contacts(rows,suggest_contact_mapping(headers))
    assert len(records)==3
    assert len(records[0]['cc'])==2
    assert records[0]['cc'][0] in records[1]['cc']
    assert all(i.startswith('Warning:') for i in issues)
    headers,rows=read_table(EXAMPLES/('invoices.'+suffix))
    records,issues=map_invoices(rows,{h:h for h in headers})
    assert len(records)==4 and issues==[]


def test_custom_mapping_and_conflicts():
    records,issues=map_contacts([{'Ref':'001','Venue':'Fictional','Mail':'invalid'}],{'CustomerID':'Ref','Name':'Venue','To':'Mail'})
    assert not records and issues
    records,issues=map_contacts([{'Ref':'001','Venue':'Fictional','Mail':'first@example.com','Copies':'first@example.com'}],{'CustomerID':'Ref','Name':'Venue','To':'Mail','Cc':'Copies'})
    assert not records and issues


def test_duplicates_reject_and_columns_require_mapping():
    row={'CustomerID':'001','InvoiceNumber':'1','PDFPath':r'C:\CEB\1.pdf'}
    records,issues=map_invoices([row,row],{k:k for k in row})
    assert len(records)==1 and issues
    assert records[0]['PDFPath']==r'C:\CEB\1.pdf'
    records,issues=map_invoices([row],{})
    assert not records and issues


def test_formula_cells_rejected(tmp_path):
    workbook=Workbook()
    workbook.active.append(['CustomerID','Name','To'])
    workbook.active.append(['=1+1','Fictional','a@example.com'])
    path=tmp_path/'formula.xlsx'
    workbook.save(path)
    with pytest.raises(ValueError,match='values only'):
        read_table(path)


def test_optional_account_fields_preserve_unmapped_values_and_clear_mapped_blanks(tmp_path):
    from ceb_emailer.service import Service
    from ceb_emailer.storage import Store
    svc=Service(Store(tmp_path/'data'))
    row={'A/C':'001','Name':'Fictional','Email':'a@example.com','Address1':'First Street','Address2':'Town','Address3':'County','Contact':'Alex','2nd E Mail':'BACKUP@EXAMPLE.COM','Cc':'copy@example.com','Group':'Venues','Active':'no'}
    records,issues=map_contacts([row],suggest_contact_mapping(row))
    assert issues==[] and records[0]['second_email']==['backup@example.com']
    saved=svc.save_customer(records[0])
    assert saved['address1']=='First Street' and saved['contact']=='Alex' and not saved['active']
    legacy,issues=map_contacts([row],{'CustomerID':'A/C','Name':'Name','To':'Email'})
    assert issues==[]
    assert not (set(legacy[0]) & {'address1','contact','second_email','cc','group','active'})
    updated=svc.save_customer(legacy[0])
    assert updated==saved
    blanks=dict(row,Address1='',Contact='',**{'2nd E Mail':'','Cc':'','Group':''})
    cleared,issues=map_contacts([blanks],suggest_contact_mapping(blanks))
    assert issues==[]
    saved=svc.save_customer(cleared[0])
    assert saved['address1']==saved['contact']==saved['group']==''
    assert saved['second_email']==saved['cc']==[]


def report_workbook(path, *, formula_row=None, unlabelled=False):
    from zipfile import ZipFile, ZIP_DEFLATED
    import re
    workbook=Workbook()
    sheet=workbook.active
    sheet.title='OwnersListingExcel'
    sheet['E2']='Fictional Entertainment'
    sheet['A3']='08/12/2026 15:18:56'
    sheet['A6']='Customer Listing'
    columns={'B':'A/C','C':'Name','F':'Phone','G':'Fax','H':'Address1','K':'Address2','L':'Address3','M':'Address4','N':'Contact','O':'Email','P':'2nd E Mail','Q':'Type'}
    for col,name in columns.items():
        sheet[f'{col}10']=name
    for number,account,email in [(11,7,'one@example.com'),(12,'00008','two@example.com')]:
        sheet[f'B{number}']=account
        sheet[f'C{number}']='Fictional venue '+str(number)
        sheet[f'H{number}']='First Street'
        sheet[f'K{number}']='Town'
        sheet[f'L{number}']='County'
        sheet[f'N{number}']='Alex'
        sheet[f'O{number}']=email
        sheet[f'Q{number}']='Customer'
    sheet['B11'].number_format='00000'
    sheet['P11']='backup@example.com'
    if formula_row:
        sheet[f'A{formula_row}']='=1+1'
    if unlabelled:
        sheet['D11']='Unlabelled data'
    workbook.save(path)
    # Match the accounting export, whose worksheet omits the optional dimension tag.
    with ZipFile(path) as archive:
        contents={entry.filename:archive.read(entry.filename) for entry in archive.infolist()}
    contents['xl/worksheets/sheet1.xml']=re.sub(rb'<dimension[^>]*/>',b'',contents['xl/worksheets/sheet1.xml'])
    with ZipFile(path,'w',ZIP_DEFLATED) as archive:
        for name,value in contents.items():
            archive.writestr(name,value)


def test_sparse_accounting_report_preamble_missing_dimensions_and_account_format(tmp_path):
    path=tmp_path/'accounts.xlsx'
    report_workbook(path)
    headers,rows=read_table(path)
    assert len(headers)==12 and len(rows)==2
    assert rows[0].source_row==11 and rows[1].source_row==12
    mapping=suggest_contact_mapping(headers)
    assert mapping=={'CustomerID':'A/C','Name':'Name','Address1':'Address1','Address2':'Address2','Address3':'Address3','Contact':'Contact','To':'Email','SecondEmail':'2nd E Mail'}
    records,issues=map_contacts(rows,mapping)
    assert issues==[] and [r['id'] for r in records]==['00007','00008']
    assert records[0]['address1']=='First Street' and records[0]['second_email']==['backup@example.com']
    assert not any(key in records[0] for key in ('Phone','Fax','Address4','Type','dropbox_url','invoice_folder'))
    rows[1]['Email']='bad-email'
    _,issues=map_contacts(rows,mapping)
    assert issues[0].startswith('Row 12:')


@pytest.mark.parametrize('row',[2,11])
def test_report_formulas_rejected_in_preamble_and_data(tmp_path,row):
    path=tmp_path/'accounts.xlsx'
    report_workbook(path,formula_row=row)
    with pytest.raises(ValueError,match='values only'):
        read_table(path)


def test_report_unlabelled_data_is_not_silently_discarded(tmp_path):
    path=tmp_path/'accounts.xlsx'
    report_workbook(path,unlabelled=True)
    with pytest.raises(ValueError,match='Row 11.*unlabelled'):
        read_table(path)


def test_secondary_email_validation_is_separate_from_recipient_roles():
    row={'A/C':'001','Name':'Fictional','Email':'first@example.com','Second Email':'FIRST@EXAMPLE.COM'}
    records,issues=map_contacts([row],suggest_contact_mapping(row))
    assert issues==[] and records[0]['second_email']==['first@example.com']
    row['Second Email']='not-an-email'
    records,issues=map_contacts([row],suggest_contact_mapping(row))
    assert records==[] and 'Second Email' in issues[0]


def test_alias_suggestions_do_not_guess_between_ambiguous_columns():
    mapping=suggest_contact_mapping(['A/C','Name','Email','To','Second Email'])
    assert mapping['CustomerID']=='A/C' and mapping['SecondEmail']=='Second Email'
    assert 'To' not in mapping
