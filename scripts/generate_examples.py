"""Regenerate fictional, clearly labelled sample files. Never contains customer data."""
from pathlib import Path
import csv
from openpyxl import Workbook
from pypdf import PdfWriter

ROOT = Path(__file__).resolve().parents[1] / 'examples'
ROOT.mkdir(exist_ok=True)
(ROOT / 'Invoices').mkdir(exist_ok=True)
contacts = [
    ['DEMO-001','Harbour Arts (fictional)','1 Fictional Quay','Sample Harbour','Demo County','Alex Sample','harbour@example.com','harbour-office@example.com','books@example.com;accounts@example.com','','Demo','true'],
    ['DEMO-002','Orchard Theatre (fictional)','2 Example Lane','Sample Village','Demo County','Sam Example','orchard@example.com','orchard-office@example.com','books@example.com','','Demo','true'],
    ['DEMO-003','Lighthouse Events (fictional)','3 Sample Road','Example Town','Demo County','Jamie Demo','events@example.com','','','','Demo','true'],
]
invoices = [['DEMO-001','DEMO-1001','DEMO-1001.pdf'],['DEMO-001','DEMO-1002','DEMO-1002.pdf'],['DEMO-002','DEMO-1003','DEMO-1003.pdf'],['DEMO-003','DEMO-1004','DEMO-1004.pdf']]
for name, headers, rows in [('contacts',['A/C','Name','Address1','Address2','Address3','Contact','Email','Second Email','Cc','Bcc','Group','Active'],contacts),('invoices',['CustomerID','InvoiceNumber','PDFPath'],invoices)]:
    with (ROOT / (name+'.csv')).open('w',newline='',encoding='utf-8-sig') as file:
        writer=csv.writer(file)
        writer.writerow(headers)
        writer.writerows(rows)
    workbook=Workbook()
    sheet=workbook.active
    sheet.title='Customers' if name=='contacts' else 'Invoice mapping'
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    sheet.freeze_panes='A2'
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width=max(18,min(58,max(len(str(c.value or '')) for c in column)+3))
    workbook.save(ROOT/(name+'.xlsx'))
def write_dummy_pdf(path, cid, number):
    # Standard PDF text operators keep the fixtures readable without another PDF library.
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    writer=PdfWriter()
    page=writer.add_blank_page(width=595,height=842)
    font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
    page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):writer._add_object(font)})})
    content=DecodedStreamObject()
    text=f'BT /F1 22 Tf 55 760 Td (CEB - FICTIONAL TEST INVOICE) Tj 0 -45 Td /F1 14 Tf (Invoice: {number}) Tj 0 -25 Td (Customer: {cid}) Tj 0 -35 Td (DUMMY PDF - NOT PAYABLE) Tj ET'
    content.set_data(text.encode('ascii'))
    page[NameObject('/Contents')]=writer._add_object(content)
    writer.add_metadata({'/Title':'FICTIONAL TEST '+number,'/Author':'CEB Emailer samples'})
    writer.write(path)


for cid, number, filename in invoices:
    write_dummy_pdf(ROOT/'Invoices'/filename, cid, number)

monthly_folder = ROOT / 'Monthly invoices' / '2026-11'
monthly_folder.mkdir(parents=True, exist_ok=True)
venue_names = {row[0]: row[1] for row in contacts}
for cid, number, _ in invoices:
    filename = f'{venue_names[cid]}_2026-11-30_{number}.pdf'
    write_dummy_pdf(monthly_folder/filename, cid, number)
# This intentionally unmatched venue demonstrates explicit account assignment.
write_dummy_pdf(monthly_folder/'Unlisted Venue (fictional)_2026-11-30_DEMO-1099.pdf', 'UNASSIGNED', 'DEMO-1099')
print('Created fictional CSV/XLSX templates, four mapped PDFs and five monthly-folder dummy PDFs in examples/.')
