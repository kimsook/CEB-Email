"""Small SQLite persistence layer shared by the desktop and independent worker."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def default_data_dir():
    if sys.platform == 'win32':
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'CEB Emailer'
    return Path(os.environ.get('XDG_DATA_HOME', str(Path.home() / '.local' / 'share'))) / 'ceb-emailer'


DEFAULTS = {
    'mode': 'mock', 'smtp_host': 'smtp.cloudisp.net', 'smtp_port': 465,
    'imap_host': 'imap.cloudisp.net', 'imap_port': 993,
    'username': 'abass@ceb.ie', 'from_address': 'abass@ceb.ie', 'reply_to': '',
    'display_name': 'Central Entertainment Bureau', 'sent_folder': '',
    'sent_policy': 'append', 'authorised_from': ['abass@ceb.ie'],
    'signature': 'Central Entertainment Bureau\nCEB · ceb.ie', 'allowlist': [],
    'rate_seconds': 5, 'max_recipients': 50, 'max_attachment_mb': 15,
    'overdue_minutes': 60,
}


def customer_record(data):
    """Present the current contact schema without rewriting saved history or old rows."""
    result = dict(data)
    for key in ('dropbox_url', 'invoice_folder'):
        result.pop(key, None)
    for key in ('address1', 'address2', 'address3', 'contact'):
        result[key] = result.get(key) or ''
    result['second_email'] = result.get('second_email') or []
    return result


class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Store:
    def __init__(self, data_dir=None):
        self.root = Path(data_dir) if data_dir else default_data_dir()
        self.root.mkdir(parents=True, exist_ok=True)
        if sys.platform != 'win32':
            self.root.chmod(0o700)
        self.db_path = self.root / 'emailer.sqlite3'
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS customers(id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS templates(id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, data TEXT NOT NULL,
                    status TEXT NOT NULL, due_at TEXT, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,data TEXT NOT NULL,raw BLOB NOT NULL,state TEXT NOT NULL,
                    sent_state TEXT NOT NULL,due_at TEXT,updated_at TEXT NOT NULL,result TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS worker_state(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS preferences(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL, approved_at TEXT NOT NULL, due_at TEXT NOT NULL,
                    review_digest TEXT NOT NULL, action TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS messages_due ON messages(state,due_at);
                CREATE INDEX IF NOT EXISTS messages_batch ON messages(batch_id);
                CREATE INDEX IF NOT EXISTS messages_history_time ON messages(updated_at DESC,id DESC);
            ''')

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=30, factory=Connection)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=30000')
        return db

    def settings(self):
        result = json.loads(json.dumps(DEFAULTS))
        with self.connect() as db:
            for row in db.execute('SELECT key,value FROM settings'):
                if row['key'] in DEFAULTS:
                    result[row['key']] = json.loads(row['value'])
        return result

    def save_settings(self, data):
        unknown = set(data) - set(DEFAULTS)
        if unknown:
            raise ValueError('Unknown settings: ' + ', '.join(sorted(unknown)))
        with self.connect() as db:
            for key, value in data.items():
                db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                           (key, json.dumps(value)))
        return self.settings()

    def get_preference(self, key, default=None):
        with self.connect() as db:
            row = db.execute('SELECT value FROM preferences WHERE key=?', (key,)).fetchone()
        return json.loads(row['value']) if row else default

    def save_preference(self, key, value):
        with self.connect() as db:
            db.execute('INSERT INTO preferences VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, json.dumps(value)))
        return value

    def list_customers(self):
        with self.connect() as db:
            records = [json.loads(r['data']) for r in db.execute('SELECT data FROM customers ORDER BY id')]
        return [customer_record(data) for data in records]

    def save_customer(self, data):
        data = customer_record(data)
        with self.connect() as db:
            db.execute('INSERT INTO customers VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                       (data['id'], json.dumps(data)))
        return data

    def get_customer(self, customer_id):
        with self.connect() as db:
            row = db.execute('SELECT data FROM customers WHERE id=?',(customer_id,)).fetchone()
        if not row:
            return None
        return customer_record(json.loads(row['data']))

    def delete_customer(self, customer_id):
        with self.connect() as db:
            return db.execute('DELETE FROM customers WHERE id=?',(customer_id,)).rowcount==1

    def list_templates(self):
        with self.connect() as db:
            return [json.loads(r['data']) for r in db.execute('SELECT data FROM templates ORDER BY id')]

    def save_template(self, data):
        with self.connect() as db:
            db.execute('INSERT INTO templates VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                       (data['id'], json.dumps(data)))
        return data

    def delete_template(self, template_id):
        with self.connect() as db:
            return db.execute('DELETE FROM templates WHERE id=?',(template_id,)).rowcount==1
