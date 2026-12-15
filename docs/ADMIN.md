# Administrator setup

## Account and mail service

Load fictional samples and prepare a review to try the workflow. Use **Dummy run — no emails sent** in the review for local checks. It does not submit email, open a mailbox connection, approve or queue the batch, or prove that a recipient mailbox exists. New reviews are prepared for real delivery; **Send now** and **Schedule** require explicit approval.

Observed account settings supplied with the brief:

| Setting | Initial value |
|---|---|
| SMTP host / port | `smtp.cloudisp.net` / `465`, implicit TLS |
| IMAP host / port | `imap.cloudisp.net` / `993`, implicit TLS |
| Authentication username | `abass@ceb.ie` |
| From address | `abass@ceb.ie` |
| Reply-To | Explicitly blank unless CEB chooses an address |
| Sent destination | Select the existing server folder after discovery when mailbox copying is enabled |

Both connections verify the certificate chain and hostname. There is no insecure TLS switch or alternate-account fallback. Save the password in Settings; Windows uses Credential Manager, under the currently logged-in Windows user. The explicit connection-test button checks the real mailbox login; it does not send an email. With mailbox copying enabled, it checks SMTP and IMAP and lists folders. With copying off, **Test email connection** checks SMTP only, without connecting to IMAP or discovering folders. The review's Dummy run performs local checks without reading the credential store or connecting to SMTP/IMAP.

For initial setup, enter the account details and password directly into the form. When mailbox copying is enabled, click **Test connection and find Sent folder** and choose the correct existing Sent folder from the returned names. With copying off, click **Test email connection** for an SMTP-only test; no IMAP host or Sent folder is required. Progress appears below the button and a popup reports success or the error. An entered password is used temporarily for this test; it is stored securely only when you click **Save settings**. With the password field blank, the test reads this account's existing saved credential; approve a desktop wallet prompt if one appears. Save Settings after a successful test. The saved account settings, selected folder and password are remembered at future launches; repeat the test after changing connection settings or investigating connection errors, not at every login. The complete discovered folder list is temporary. If discovery is unavailable and mailbox copies are required, confirm the exact existing IMAP name with BWF; do not assume `Sent` or `Sent Items`.

**Mailbox Sent copies** has two choices. **Save a copy in my mailbox’s Sent folder** uses IMAP to search for the Message-ID and append a copy when needed (`append` policy). **Don’t save a copy in my mailbox** skips IMAP copying, searching and retrying (`none` policy). Sending with copying off requires valid SMTP settings, but no IMAP host or Sent folder; an accepted message records **Mailbox copy not requested** and does not leave its batch pending for filing. Both choices retain SMTP results and the immutable message copy in the local **Sending history**. Sent is the destination for delivered copies; Outbox means messages waiting to send.

This setting controls only CEB Emailer: an email provider may independently save Sent copies. Confirm provider behaviour before choosing app-managed copies, since delayed provider auto-filing can still create a duplicate after a search-before-append. Verify the chosen behaviour with a controlled real delivery test; a local Dummy run cannot test server filing. Save Settings, then prepare a new review to apply a changed choice. Existing frozen reviews and queues retain their earlier copying policy, including legacy `provider` searches without append. An existing `provider` preference appears as **Don’t save a copy in my mailbox** in the simplified form; only saving changes the preference for future reviews, never earlier batch configuration.

Confirm provider recipient, attachment/message size and rate limits. Configure a suitably lower decoded attachment limit to allow for MIME/base64 overhead (roughly one third more than the PDF sizes). Limits include all To, Cc and Bcc recipients. The worker sends sequentially.

`info@ceb.ie` starts unauthorised. A forwarding address is insufficient. Verify the mailbox/alias and permission to use that From with BWF; only then enter it as From and check the confirmation for that selected sender. Authentication username, From, Reply-To and Sent folder remain distinct. Changing the password for the same mailbox updates the secure credential entry; credentials are not copied into approved batches.

For testing with another mailbox you own, enter its exact address in both Authentication username and From. A valid mailbox login address can send as itself; a different alias requires explicit confirmation. Sender permissions are tied to the SMTP host, port and username, and are cleared when that account changes. The settings form also clears the old Sent folder so the new account's existing folder can be selected. The new mailbox uses its own secure credential entry; it never falls back to the previous account's password. Existing reviewed batches retain their original account, so prepare a fresh test batch after switching.

## Contacts and spreadsheets

Use `examples/contacts.xlsx` or `.csv` as a template, or open a Customer Listing Excel report. Main customer fields are A/C, Name, Address 1, Address 2, Address 3, Contact, Email and Second Email. A/C is the stable account ID and Email supplies the To recipients; Second Email is stored for reference only and is never used as a sending recipient. `{greeting_name}` uses Contact when available and otherwise the company name; the Standard invoice email uses this greeting. `{customer_name}` always uses the company name. Address fields are stored details and are not automatically inserted into messages. Optional advanced fields Cc, Bcc, Group and Active remain supported.

The importer recognises report headings such as `A/C`, `Address1` and `2nd E Mail`, including Customer Listing workbooks with title/preamble rows above the table. Legacy `CustomerID` and `To` headings remain supported. IDs are text; format A/C and InvoiceNumber cells as Text to preserve leading zeroes before entering values. Multiple sending addresses use commas or semicolons. CSV must be UTF-8. XLSX uses its saved active sheet, and formulas are rejected rather than evaluated; save a values-only copy if needed.

In **Customers → Import Excel/CSV**, choose the workbook, inspect the suggested mappings and click **Preview mapped records**. Review duplicate IDs, invalid addresses and existing-account conflicts before clicking **Save**. Replacing existing A/C records requires explicit confirmation. Opening and previewing a source workbook does not change it or the customer database. Unmapped optional customer fields preserve their existing values on replacement; deliberately mapped blank detail/address cells clear those values. Shared bookkeepers are allowed and flagged; never merge customers because they share an address. One customer's two bookkeepers belong in that customer's Cc list.

To correct a source-data error for this import, choose **Review / correct source rows**. The first column identifies the original Excel/CSV row and cannot be edited; double-click the mapped source cells to edit their values. **Use corrections** keeps those changes in memory and reruns the preview; **Cancel** discards that window's edits. Neither action writes to the original spreadsheet or customer database. Unresolved errors block the entire import, with no automatic skipping or guessed repairs. Validation includes the final merged customer details, so an unmapped saved Cc/Bcc address that conflicts with the newly imported Email also blocks saving. The main **Save**, after any replacement approval, imports the complete validated set in one database transaction.

Customer Dropbox links and saved invoice folders have been removed from the current workflow. Existing reviewed messages and history are preserved; this change does not rewrite approved data or erase historical attachment copies.

## Monthly invoice PDFs

Use **Invoices → Choose folder** to list PDFs directly inside a local folder, then check **Invoice month**. The latest dated month is selected initially; the remembered month is retained when available. **Refresh folder** rereads the source files. PDFs named `<venue>_YYYY-MM-DD_<invoice>.pdf` supply the venue, calendar date and invoice reference. PDFs with unreadable dates/filenames appear under **Needs date / filename details**, with a summary warning when that group is nonempty.

The app compares normalized venue names with saved customer names and assigns an account automatically only when the complete name has one exact match. Case, punctuation and spacing differences can match; similar or ambiguous names are not guessed. Valid exact matches start checked in **Include**; unresolved files remain unchecked. **Assign account / correct details** lets the user search active accounts and enter a valid `YYYY-MM-DD` date and invoice number, then confirm **Use this account**. Manual details are scoped to the resolved folder, filename and PDF's SHA-256; changed file contents invalidate the remembered assignment. The source files are never renamed or edited. **Open selected PDF** opens the selected source for inspection.

Check **Default email** before issuing. It remembers the selected saved template or the built-in **Standard invoice email**. The checked subset may proceed while unresolved files remain excluded, and the summary shows that selection count. Duplicate contents and duplicate invoice references for the same account block the selected batch. Exact PDFs already present in real queued, submitted or uncertain batches carry history warnings and start unchecked. Review the earlier results before intentionally including one again; this is a history check, not a claim that the app can establish whether a recipient read an invoice.

**Issue invoices** replaces the current **Invoice batch** draft's invoice rows, selected accounts, local folder and shared attachments with the chosen monthly selection. It loads the chosen template and lists the exact PDFs per account. Return to **Invoices** to change the month, folder or assignments. It does not import customers, edit the source PDFs or send a message. **Prepare batch for review** rechecks the actual PDF hashes, validates recipients, embeds the exact attachment bytes and opens the full batch review. **Dummy run — no emails sent** checks the complete saved batch locally. Sending requires the user to check the review acknowledgement and explicitly approve **Send now** or **Schedule**. Reported setup errors must be resolved and a new review prepared before sending. Every new month needs a new review; there is no recurring reuse of the previous month's attachments.

Use `examples/Monthly invoices/2026-11` to try the workflow through preview and the local Dummy run, without approving sending. Four fictional PDFs match the three sample venues, with two invoices for Harbour Arts. A fifth, `Unlisted Venue (fictional)`, deliberately requires an account assignment. All PDFs are clearly marked fictional and not payable. Keep the unmatched file excluded unless intentionally testing its assignment. Do not send to the fictional sample email addresses.

## Advanced invoice mapping

**Invoice batch** also supports an explicit mapping spreadsheet with CustomerID, InvoiceNumber and PDFPath. CustomerID matches the customer's A/C exactly. Use exact paths relative to the chosen local PDF folder, or absolute paths inside it. The app never guesses spreadsheet matches from names or uploads customer folders. Ensure all source PDFs are locally readable before review. Duplicate invoice entries, repeated file mappings, missing customers, recipient conflicts and unreadable/encrypted PDFs block preparation. Each selected customer must have at least one invoice in that batch. The app checks that each resolved PDF stays inside the selected folder, including symbolic-link targets.

## Controlled real delivery test — user triggered only

1. Confirm the test with the intended mailbox owners. Obtain their approved, controlled addresses directly; none are supplied in this project.
2. Create a **dedicated test customer** with only those controlled addresses. Configure To, Cc and Bcc deliberately. Do not select real customers or fictional `example.com` recipients for a live test.
3. Check every To, Cc and Bcc field carefully. The current Settings page has no Delivery Mode or live-test allowlist; explicit **Send now** or **Schedule** approval authorises real email for new reviews.
4. Use only dummy PDFs from `examples/Invoices`, or clearly labelled dummy copies. Import a tiny mapping using the dedicated test customer's A/C as CustomerID. Do not retain sample CustomerIDs in that mapping.
5. Prepare a new review. Check From, Reply-To, every recipient, subject, complete text, invoice numbers and every attachment. Open the saved PDFs from the review. Run **Dummy run — no emails sent** for local validation; this step does not contact recipients or mail servers.
6. Explicitly approve **Send now**. This is the action that authorises the real test submission. Run the worker if needed. No setup script or automatic test approves a live batch.
7. Check results in History. Ask the controlled testers to confirm receipt, intended sender and recipients, and intact dummy PDFs. If mailbox copying is enabled, confirm exactly one correct Sent copy in BWF webmail, Outlook and the phone. If it is disabled, expect **Mailbox copy not requested** in the app; the provider may still create a copy independently.
8. Check for unexpected duplicate Sent filing or delivery. Correct the filing policy before repeating, using a newly reviewed dummy batch. Never resend an uncertain item merely because a Sent copy is missing.
9. Only after these checks, prepare operational communications. Each new batch still needs its own review and approval.

The app cannot determine from arbitrary PDF content whether it is fictional test data. Preview the attachments carefully. The local Dummy run checks saved-message integrity and recipient syntax; it cannot prove that a mailbox exists, that SMTP will accept a message, or that delivery will reach an inbox.

Earlier saved reviews and queued batches retain their original Mock, Live test or Live configuration. They are never automatically converted by the current Settings page or Dummy run. Legacy Mock actions are labelled as simulations, and historical Live test restrictions remain in force for those saved batches. Prepare a fresh review when the sending configuration needs to change.

## Finding and exporting history

**Sending history** defaults to **This month**, ordered by **Last updated**, newest first, with 50 records per page. **Previous** and **Next** move through the matching results, and the summary shows the displayed range and total count. Other date choices are **Today**, **Last month**, **This year**, **All history** and **Custom dates**. Custom **From** and **To** values use `YYYY-MM-DD` and include both dates. Boundaries follow Europe/Dublin local time, including daylight-saving changes. The filter uses the record's last update, rather than its original invoice month; a status change can bring an older message into the current date range.

Search and date filters apply together. Search matches literal Unicode text in customer, recipient, subject, Message-ID or result; wildcard-looking characters such as `%` and `_` remain literal. Select **All history** when investigating an older result without a known date. **Export filtered CSV** exports all matching rows across pages, rather than only the current 50. Filtering and paging do not remove records or stored message copies; this feature introduces no automatic retention purge.

The list uses indexed metadata queries without loading stored RFC message or PDF bytes. Startup reads lightweight batch summaries; complete messages and attachment copies are loaded when needed for a review or attachment. This keeps the visible list bounded as history grows. The database and its retained attachments still need the normal backup procedure.

**Cancel remaining emails** remains a whole-batch action. Its explicit confirmation identifies the batch and waiting count, including emails outside the current date/search filters or page. It cannot recall accepted messages, and an email already sending may finish.

## Scheduling and recovery

Run `scripts/register-worker.ps1` under the same Windows account. The Task Scheduler entry is **CEB Emailer approved queue**. It runs each minute while logged on, with overlapping scheduled instances disabled. A process lock also prevents concurrent desktop/CLI/task workers from submitting the same local queue. The PC must be on, awake and online; this is not a cloud service. Review an overdue hold explicitly before releasing it.

An **Outcome uncertain** result stops automatic submission. Inspect the recipient results, BatchID and Message-ID in History. Compare server/provider logs and the mailbox, and confirm with recipients if needed. A Sent copy may be a useful clue but is not proof of delivery. The app deliberately has no automatic resend button for these items. After reconciliation, prepare a new batch for only the recipients who genuinely need another submission and review again. Retain the original history.

For partial acceptance, a new batch must exclude recipients already accepted by SMTP. For an explicit failure before submission, correct the cause and create a fresh reviewed batch. Failed items are not silently retried by restarting the app.

**Sent copy pending** retries only IMAP filing for batches that originally requested mailbox filing. Choose **Save a copy in my mailbox’s Sent folder** in Settings for new reviews that need app-managed mailbox copies, or **Don’t save a copy in my mailbox** to retain only the app's local history without IMAP operations. Save and prepare a new review after changing the choice; earlier queued batches are unchanged. Legacy `provider` batches continue checking for provider-created copies without uploading them.

For an earlier delivered message whose original setup included mailbox filing, select its row in **Sending history** and click **Save missing Sent copy**. The confirmation shows the original mailbox and Sent folder. This action searches for the exact Message-ID before saving the original message through IMAP; it cannot resubmit SMTP, and it does not change the earlier review or recipient results. A separate audited filing override allows pending repairs to continue on later worker runs. An uncertain APPEND remains search-only; **Check uncertain Sent copy** never clears that hold or issues another APPEND. If the copy stays absent, inspect the mailbox/provider before any manual repair. History retains SMTP and filing results separately.

For later always-on hosting, move the worker and its intact approved database/attachments to exactly one secured host, provision that host's secure credentials, and disable the old worker. This migration is not automatic and requires its own access/backup design.
