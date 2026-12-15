# CEB Emailer

Windows-first desktop application for Central Entertainment Bureau. It sends one reviewed message per customer, groups that customer's selected invoice PDFs, and preserves approved content in a persistent local queue. No Outlook, Power Automate or ChatGPT connection is needed at runtime.

Python 3.12, PySide6 (Qt desktop widgets), SQLite, Python's SMTP/IMAP clients, openpyxl, pypdf and keyring form a small, maintainable stack. The interface and worker share application services but run independently. Preparing a review never sends email. In the review, **Dummy run — no emails sent** checks the saved messages, recipient addresses and attachment copies locally. Real sending requires explicit **Send now** or **Schedule** approval.

In Settings, the connection test checks the real mailbox login with visible progress and a result popup. It sends no email. With **Save a copy in my mailbox’s Sent folder** selected, **Test connection and find Sent folder** checks SMTP and IMAP; choose the correct Sent folder before saving. With **Don’t save a copy in my mailbox** selected, **Test email connection** checks SMTP only, without an IMAP connection or folder discovery. Entered test passwords are saved only with **Save settings**. The mailbox settings and selected folder are remembered; testing is needed during initial setup or after connection settings change or errors occur, not at every app launch. Sending with copying off needs no IMAP host or Sent folder; SMTP settings are still required.

## Windows setup

1. Install **Python 3.12, 64 bit**, with the Python launcher, from [python.org](https://www.python.org/downloads/windows/).
2. Copy this entire folder to a permanent local folder, for example `C:\CEB Emailer`. Keep the app's local database in its normal local data folder, outside cloud-synced folders.
3. In PowerShell, from this project folder, run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\setup-windows.ps1
   ```

4. Double-click **Launch CEB Emailer.cmd**. For a terminal launch:

   ```powershell
   .\.venv\Scripts\python.exe -m ceb_emailer
   ```

5. Follow [administrator setup](docs/ADMIN.md), then the [everyday guide](docs/USER.md).

The initial database is empty. Load the fictional demo customers with the interface's sample-data action. CSV/XLSX templates and readable dummy PDFs are in `examples/`. For the monthly workflow, open **Invoices** and choose `examples/Monthly invoices/2026-11`. Filenames use `<venue>_YYYY-MM-DD_<invoice>.pdf`; the app matches unambiguous exact venue names to saved accounts. Check the assignments, leave unmatched files unchecked or assign them yourself, then choose **Issue invoices** to open the existing email composer. Nothing sends until you prepare, review and approve the batch. **Invoice batch** remains available for an explicit spreadsheet mapping using `examples/Invoices` and `examples/invoices.xlsx`.

Customer records include **A/C**, **Name**, **Address 1**, **Address 2**, **Address 3**, **Contact**, **Email** and **Second Email**. Email supplies the normal To recipients; Second Email is stored only and is never added to To, Cc or Bcc. Optional advanced Cc, Bcc, Group and Active fields remain available. Customer Listing Excel reports with title rows above their column headings are supported, as are ordinary CSV/XLSX tables. Importing shows a preview first and requires an explicit save. **Review / correct source rows** lets the user correct imported values in memory while leaving the source spreadsheet unchanged; unresolved errors block the whole import. Customer records no longer include Dropbox links or saved invoice folders; choose an ordinary local PDF folder when preparing an invoice batch.

**Sending history** opens at **This month**, with the newest updated records first and 50 records per page. Choose **Today**, **Last month**, **This year**, **All history** or **Custom dates** to find other results. Date ranges use each record's **Last updated** time in Europe/Dublin, rather than its invoice month. Search and dates work together; **Export filtered CSV** includes all matching records across every page. These controls do not delete older history.

## Background worker on Windows

Register once, under the **same Windows user** who saved the mailbox password:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\register-worker.ps1
```

Windows Task Scheduler runs the approved queue every minute while that user is logged on. The desktop window can be closed. The PC must be **powered on, awake and connected**. This configuration deliberately uses the interactive user's secure credential store; it does not promise unattended sending after logout. A substantially overdue batch is held for a fresh review (default: 60 minutes). A missing or unreadable credential fails safely.

For a one-off worker run:

```powershell
.\.venv\Scripts\python.exe -m ceb_emailer --worker --once
```

To remove the task, run `scripts/unregister-worker.ps1`. To use another data folder, pass `--data-dir` to the app/worker and the identical `-DataDir` to task registration. Do not copy one queued database onto two computers or a network share: local process locks cannot prevent delivery from independent copies.

## Windows distribution build

Build **on Windows**; Linux cannot produce the supported Windows executable:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build-windows.ps1
```

Distribute the whole `dist\CEB Emailer` directory. Run `CEB Emailer.exe`. To register the packaged worker from the source scripts:

```powershell
.\scripts\register-worker.ps1 -Executable 'C:\CEB Emailer\CEB Emailer.exe'
```

Unsigned executables may need organisation approval on the client's PC. Qt/Python/dependency licenses must accompany any external distribution; review the bundled dependency notices before shipping outside CEB.

## Linux development

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q ceb_emailer
.venv/bin/python -m ceb_emailer
```

For an offscreen desktop check: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m ceb_emailer --smoke-test --data-dir /tmp/ceb-smoke`.

## Structure and storage

- `storage.py`: SQLite contacts, templates, immutable RFC message bytes, batch manifests, queue states and history.
- `service.py`: validation, exact invoice mapping, personalised snapshots, review digests, explicit approval and scheduling.
- `invoices.py`: selected monthly-folder PDF listing, filename parsing and unambiguous venue/account matching.
- `delivery.py`, `worker.py`: sequential submission, process exclusion, crash handling, Sent filing and overdue holds; no UI imports.
- `mail.py`: verified implicit TLS SMTP/IMAP, native OS credential store, recipient results and Sent-copy reconciliation.
- `imports.py`: UTF-8 CSV and values-only XLSX import with explicit column mapping.
- `ui.py`: desktop workflow; `scripts/`: setup, packaging, Windows task registration and fixture generation.

Data lives in `%LOCALAPPDATA%\CEB Emailer` on Windows and `$XDG_DATA_HOME/ceb-emailer` (normally `~/.local/share/ceb-emailer`) on Linux. Approved attachment bytes are embedded in stored messages. Preview files are extracted into the private data directory. Passwords are saved only in the native OS credential store, keyed by explicit SMTP host and username. They are never in SQLite, exports or source. Protect the Windows login and disk; the database and history contain business data and are not independently encrypted.

The history list uses an indexed SQLite metadata query with date filtering and pagination; it does not load stored email or PDF bytes for the list. Startup uses lightweight batch summaries. Complete saved messages are loaded when opening a review or attachment, so a growing archive does not require loading all historical attachments into the interface.

Back up the data folder while **both the app and scheduled worker are stopped**, including SQLite sidecar files if present. Restore only with the worker disabled, then review restored queue states before enabling it. An old backup can contain mail already delivered after that backup was made. Do not blindly restart sending from an old queue.

## Delivery semantics and limits

SMTP acceptance means the outgoing server accepted the message; it does not prove inbox delivery or reading. Partial rejection is recorded per recipient and never automatically retried. Timeouts/crashes during submission are held as uncertain. A stable Message-ID helps reconciliation but cannot guarantee duplicate prevention outside this one queue.

Sent filing is separate. In **Settings → Mailbox Sent copies**, choose **Save a copy in my mailbox’s Sent folder** for the app to save delivered mail through IMAP, or **Don’t save a copy in my mailbox** to skip mailbox copying, searches and retries. The latter records **Mailbox copy not requested** and does not keep an accepted batch pending for a copy. Both choices retain results and the immutable message copy in the app's local **Sending history**. This controls CEB Emailer only; an email provider may independently save its own Sent copy. Sent holds delivered mail; Outbox means mail waiting to send.

When mailbox copying is requested, a failed or uncertain Sent operation never causes another SMTP submission. The app searches for the exact Message-ID before appending. If APPEND might have succeeded but its response was lost, subsequent runs search only; manual reconciliation is required if the copy stays absent. Provider auto-filing may be delayed, so search-before-append alone cannot guarantee avoiding a provider-created duplicate.

Save Settings and prepare a new review to use a changed copying choice. Existing reviews and queued batches keep their original policy, including the earlier provider/check-only behaviour. A saved provider/check-only preference appears as **Don’t save a copy in my mailbox** in the simplified form; saving changes future settings without rewriting earlier batches. For an earlier delivered message whose original setup included mailbox filing, **Sending history → Save missing Sent copy** uses the original mailbox and saved message without sending it again. Uncertain copies remain search-only.

Sending intervals, total decoded attachment bytes per message, combined To/Cc/Bcc count and the overdue threshold are administrator configurable. Defaults are conservative app defaults, **not verified Big Wet Fish limits**. Every approved batch keeps the configuration reviewed with it. Changing Settings affects new reviews; cancel and prepare again to change a queued batch.

## Verification

See [verification record](docs/VERIFICATION.md) for automated coverage and the Windows/client checks still required. No real customer messages or mailbox connection tests are part of installation or automated testing. A local Dummy run cannot establish whether a recipient mailbox exists or whether a message will reach its inbox. For a real delivery test, use only controlled test recipients and fictional PDFs, following [administrator setup](docs/ADMIN.md).
