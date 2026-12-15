# Design and maintenance

The desktop and worker use the same local `Store` and `Service`. No application feature depends on a browser, Outlook or a hosted service. Qt is imported only for the desktop path. The background entry point can run on a later dedicated host without the UI, after explicitly migrating approved storage and credentials.

## Review and approval

`prepare_batch` reads and validates selected source files, matches invoices by exact CustomerID/path, personalises content, and generates a stable Message-ID per customer. It stores the complete RFC message bytes plus recipient and attachment manifests in one SQLite transaction. Bcc is in the reviewed envelope manifest and never in transmitted headers. Every PDF's exact original bytes are embedded without transformation.

A canonical SHA-256 review digest covers all message manifests, raw-message hashes and the configuration snapshot. Approval verifies it against the displayed digest and verifies every stored raw-message hash, within a write transaction. Only `review` messages can be initially approved. Approval records retain the digest, chosen due time and approval timestamp. Reapproval only changes overdue messages and preserves earlier SMTP results.

Ordinary contact, template, setting and source-file changes never update these snapshots. SQLite contains personal/business information; the hashes detect accidental changes but are not a defence against a malicious administrator rewriting the local database and hashes.

The immutable email Date header reflects preparation time. Actual approval, scheduled due and SMTP-attempt times are retained separately in storage/history. No worker regenerates an approved message at submission time.

## Worker transitions

```mermaid
stateDiagram-v2
    [*] --> review
    review --> queued: explicit approval
    queued --> sending: persist before SMTP
    queued --> overdue: freshness deadline exceeded
    overdue --> queued: fresh explicit review
    sending --> accepted: DATA accepted
    sending --> partial: DATA accepted for some recipients
    sending --> failed: definitive pre-acceptance failure
    sending --> uncertain: DATA response lost or worker interrupted
    accepted --> accepted: retry Sent filing only
    partial --> partial: retry Sent filing only
```

A process-wide OS file lock (`msvcrt` on Windows, `flock` on Linux) covers network operations as well as state changes. A second worker exits without recovering an active worker's records. An interrupted `sending` state becomes uncertain and is never automatically resubmitted. All definite failures and partial results also remain terminal for SMTP; correcting them requires a new, explicit review.

The rate interval is measured between submission starts and saved across worker restarts. Remaining queued items are checked against the configured freshness deadline before each submission; an unusually slow campaign can therefore be held partway through. Cancellation and overdue conditions are checked again after pacing. Defaults suit a small local batch but provider limits still need confirmation.

## Sent-copy handling

`sent_state` is independent of the SMTP state: `none`, `pending`, `filing`, `filed`, or `uncertain`. For successful/partial SMTP acceptance, the worker can retry only IMAP filing. Search results are verified against the complete Message-ID because IMAP HEADER matching can be a substring search. `provider` policy searches only; `append` searches before appending. The administrator must confirm which policy matches the provider.

A timeout after APPEND starts, or a stale `filing` marker after a crash, becomes uncertain. All subsequent attempts use `reconcile_only=True` and cannot issue APPEND. This intentionally favours a visible manual repair over the risk of a second Sent copy. A crash before APPEND actually started can also leave a conservative hold. There is no automatic delivery receipt or inbox-read tracking.

`repair_sent_copies` is a separate operation with no SMTP submission path. Under the same worker lock, it validates the frozen review/message, requires real SMTP acceptance, and records an explicit `sent_filing_override` in mutable result metadata. Only the filing policy can become `append`; the original mailbox, folder, recipients, RFC bytes and approval digest stay frozen. Both the repair operation and the normal worker use the same filing helper, which commits `filing` before IMAP access. Crashes and uncertain results retain search-only behavior. Changing the current account cannot redirect an older repair.

## Account changes

The configured login mailbox can use its own address as From. Additional sender aliases require explicit confirmation through `Service.save_settings(..., confirm_sender=True)` for the selected address. Saved alias permissions are bound to the SMTP host, port and authentication username; a copied settings dictionary cannot carry them into another account. Editing those account fields clears alias confirmation and the Sent-folder selection in the interface. Password lookup remains scoped to the explicit host/username and never uses an old account as fallback. Approved message/configuration snapshots are unaffected by later account edits.

## Imports and assumptions

- Contacts use stable case-sensitive text IDs, shown as A/C. Email maps to the existing To list. Address comparisons are case-insensitive; bare addresses only, no SMTPUTF8 local parts. Keep A/C (legacy CustomerID) and InvoiceNumber columns formatted as Text in Excel to preserve leading zeroes.
- Customer details include Name, Address 1–3, Contact and Second Email. The second address is stored only; recipient construction, recipient limits, shared-recipient warnings and live-test allowlists use actual To/Cc/Bcc recipients. Neither contact/address details nor Second Email are automatically inserted into messages. Legacy customers load with empty defaults for the new optional details. Unmapped optional fields preserve existing values on customer replacement; explicitly mapped empty cells clear them.
- CSV is UTF-8 with optional BOM; XLSX uses its saved active sheet. The importer detects customer-table headings below report title/preamble rows and recognises Customer Listing aliases including A/C, Address1 and 2nd E Mail. Formulas are rejected rather than evaluated. Dates and identifiers should be explicit values. Mapping and preview are read-only; persistence requires an explicit save and confirmation before replacing existing IDs.
- Source-row correction edits only the in-memory mapped values; original Excel/CSV row numbers remain visible and read-only. Cancel discards that correction window's changes. Accepting corrections reruns preview and never writes the source spreadsheet. `preview_customers` validates merged existing and imported values, including preserved Cc/Bcc recipients. Every error blocks saving; the importer never silently drops bad rows or invents repairs. `import_customers` persists the fully validated customer set in one atomic transaction after explicit user approval.
- Customer Dropbox links and saved invoice folders are no longer part of the current editing/import or invoice-preparation workflow. Existing frozen batches and history remain intact, including older source metadata. Removing the feature does not perform a destructive history migration.
- `invoices.py` lists top-level PDFs from a user-selected local folder and parses `<venue>_YYYY-MM-DD_<invoice>.pdf`. Venue matching normalizes Unicode, case, punctuation and spacing, removes internal straight/curly apostrophes without splitting the surrounding word, then requires a single exact complete-name match to a saved active account. Word boundaries remain significant, and normalized collisions remain ambiguous even when one duplicate is inactive. It does not use fuzzy similarity, silently remove meaningful name suffixes or invent missing customers. Unmatched and ambiguous entries require explicit assignment. This is a user-triggered listing, with no background folder monitoring or automatic sending.
- The Invoices workspace groups parsed dates by month, defaults to the latest dated month, and exposes undated/malformed names in a separate **Needs date / filename details** group. The chosen folder/month and default email template are remembered. Manual account/date/reference corrections are scoped to the resolved folder, filename and SHA-256; changing the PDF invalidates them. Internal assignment rescans preserve other user exclusions. Invalid/unassigned rows remain excluded, and only the checked subset transfers to the composer.
- Monthly **Issue invoices** replaces the existing invoice composer's selected accounts, invoice rows, root and shared attachments with the checked selection, loads the built-in or selected saved template and resets its dummy flag. Preparing the draft uses `prepare_invoice_folder_batch`, which checks calendar dates, a single month, active accounts, unique account/reference pairs, unique PDF contents and current file hashes before invoking the shared `prepare_batch` immutable snapshot path. PDF hashes are also checked during attachment embedding. Issuing alone cannot approve or send. The advanced mapping-spreadsheet workflow remains available.
- `invoice_usage` compares exact PDF hashes against real live/live-test queued, sending, accepted, partial, uncertain and overdue records. Review-only, mock, failed and cancelled records do not trigger prior-submission warnings. Previously used PDFs default unchecked; history is refreshed on returning to the workspace and issuing. An intentional re-selection carries warnings into review, rather than silently bypassing the normal approval process.
- Invoice mappings use exact paths inside the selected local PDF folder. Resolved path containment blocks traversal and symlink escape. Unknown customer IDs and duplicate invoice references fail globally. Every selected customer needs mapped invoices. Reusing the same resolved file in multiple rows is blocked. Complete PDF bytes are embedded before review, so later source-file edits cannot change an approved message.
- Structurally invalid, encrypted and empty PDFs are blocked. The application does not modify invoices or provide accounting validation of their contents.
- `live_test` enforces a dummy declaration and an allowlist for all envelope recipients. Users must still inspect PDF contents. No real addresses are seeded.
- Scheduling uses Europe/Dublin and stores UTC due times. Nonexistent or ambiguous clock-change wall times are rejected. The bundled `tzdata` dependency supplies timezone data on Windows.
- No automatic SMTP retries, recurring monthly invoice reuse, cloud storage integration, multiuser shared database, cloud hosting, AI drafts or delivery/read receipt promises are included.

## Primary implementation references

- [Qt for Python deployment](https://doc.qt.io/qtforpython-6/deployment/index.html)
- [Python smtplib](https://docs.python.org/3/library/smtplib.html) and [imaplib](https://docs.python.org/3/library/imaplib.html)
- [PyInstaller platform-specific builds](https://pyinstaller.org/en/stable/)
- [Windows repeating task duration](https://learn.microsoft.com/en-us/windows/win32/taskschd/repetitionpattern-duration) and [New-ScheduledTaskTrigger](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasktrigger)
