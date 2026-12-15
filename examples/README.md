# Fictional samples only

All contacts use reserved `example.com` addresses. Names, postal addresses and contacts are invented. No files here should be sent to a live customer. Load the fictional samples in Mock mode, or import contacts.xlsx/contacts.csv with matching columns, inspect Preview and save explicitly.

For the monthly workflow, choose `examples/Monthly invoices/2026-11` in **Invoices → Choose folder**. Its PDFs use `<venue>_YYYY-MM-DD_<invoice>.pdf`. Four filenames match the three sample venues: Harbour Arts has two invoices, Orchard Theatre one and Lighthouse Events one. These four start checked under **Include**. A fifth file for **Unlisted Venue (fictional)** is deliberately unmatched and stays unchecked, so you can issue the four matched files or test **Assign account / correct details** yourself. Choose **Standard invoice email** or a saved template under **Default email**. **Issue invoices** opens the **Invoice batch** draft; tick its dummy-test checkbox again, then prepare the normal review. Sending still needs explicit approval. Use Mock mode throughout.

For advanced spreadsheet mapping, choose `examples/Invoices` as the local invoice folder and import invoices.xlsx or invoices.csv. DEMO-001 has two invoices and two bookkeeper Cc addresses. DEMO-002 shares one of those bookkeepers but keeps a separate message and its own invoice. DEMO-003 has one invoice. Every PDF in both sample folders is visibly labelled as a fictional, nonpayable test document.

The customer template contains A/C, Name, Address1, Address2, Address3, Contact, Email, Second Email, Cc, Bcc, Group and Active. Email supplies To; Second Email is stored only and receives no messages automatically. Cc and Bcc remain optional advanced sending fields. The app also recognises report headings such as `2nd E Mail` and older `CustomerID`/`To` columns.

The invoice paths are relative to the selected PDF folder, preserving the same sample mapping on Windows and Linux. CustomerID in invoice mappings matches the customer's A/C. Put A/C and InvoiceNumber columns in Text format before entering identifiers with leading zeroes. CSV must be saved as UTF-8.

`scripts/generate_examples.py` regenerates these files using openpyxl and pypdf, including the four mapping PDFs and five monthly-folder PDFs.
