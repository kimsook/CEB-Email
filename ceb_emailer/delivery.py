"""Independent, crash-conscious queue engine. No interface or automatic SMTP retry."""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .mail import MailTransport, MockTransport
from .service import digest, valid_address


class _WorkerLock:
    """Never unlink this file: every worker must lock the same inode."""
    def __init__(self, root):
        self.path = Path(root) / 'worker.lock'
        self.handle = None
        self.acquired = False

    def __enter__(self):
        self.handle = self.path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                self.handle.seek(0, os.SEEK_END)
                if not self.handle.tell():
                    self.handle.write(b'\0')
                    self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
        except OSError as exc:
            if exc.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK,errno.EWOULDBLOCK):
                self.handle.close()
                raise
        return self.acquired

    def __exit__(self, *args):
        try:
            if self.acquired:
                if os.name == 'nt':
                    import msvcrt
                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()


def _date(value):
    value = datetime.fromisoformat(value) if isinstance(value,str) else value
    if not isinstance(value,datetime) or value.tzinfo is None:
        raise ValueError('Missing or invalid timezone-aware queue date.')
    return value.astimezone(timezone.utc)


def _stamp(clock):
    return clock().isoformat()


def _change(store, message_id, clock, **values):
    with closing(store.connect()) as db, db:
        values['updated_at'] = _stamp(clock)
        db.execute('UPDATE messages SET '+ ','.join(k+'=?' for k in values) +' WHERE id=?', (*values.values(), message_id))


def _load(store, message_id):
    with closing(store.connect()) as db:
        row = db.execute('SELECT m.*,b.data AS batch_data,b.status AS batch_status FROM messages m JOIN batches b ON b.id=m.batch_id WHERE m.id=?',(message_id,)).fetchone()
        return dict(row) if row else None


def _validate(row):
    batch, data = json.loads(row['batch_data']), json.loads(row['data'])
    expected = batch.pop('review_digest')
    if digest(batch) != expected or data not in batch['messages']:
        raise ValueError('The reviewed batch or message manifest has changed.')
    if hashlib.sha256(row['raw']).hexdigest() != data['raw_sha256']:
        raise ValueError('The saved message failed its integrity check.')
    config = batch['config']
    if config['mode'] not in ('mock','live_test','live'):
        raise ValueError('Unknown sending mode.')
    if config.get('sent_policy', 'append') not in ('append', 'provider', 'none'):
        raise ValueError('Unknown Sent-copy policy.')
    if data['from_address'] != config['from_address'] or data['from_address'].lower() not in config['authorised_from']:
        raise ValueError('The reviewed sender is not authorised for this account.')
    recipients = data['to'] + data['cc'] + data['bcc']
    if not data['to'] or any(not valid_address(a) for a in recipients):
        raise ValueError('The reviewed recipients are invalid.')
    if len(set(a.lower() for a in recipients)) != len(recipients):
        raise ValueError('Conflicting recipients in the reviewed message.')
    for key in ('max_recipients','max_attachment_mb','overdue_minutes','rate_seconds'):
        if not math.isfinite(float(config[key])) or float(config[key]) < 0:
            raise ValueError('Invalid reviewed sending limits.')
    if len(recipients)>config['max_recipients']:
        raise ValueError('The reviewed message exceeds its recipient limit.')
    if sum(a['size'] for a in data['attachments'])>config['max_attachment_mb']*1024*1024:
        raise ValueError('The reviewed message exceeds its attachment limit.')
    if config['mode']=='live_test' and (not batch['dummy'] or not set(recipients).issubset(set(config['allowlist']))):
        raise ValueError('Live test requires a dummy batch and every envelope recipient in the allowlist.')
    return batch,data,config,recipients


def _refresh_batches(store,clock):
    with closing(store.connect()) as db, db:
        # Keep the status read and write atomic with cancellation in the UI.
        db.execute('BEGIN IMMEDIATE')
        for batch in db.execute('SELECT id,status FROM batches').fetchall():
            if batch['status'] in ('review','cancelled','overdue'):
                continue
            rows=db.execute('SELECT state,sent_state,due_at FROM messages WHERE batch_id=?',(batch['id'],)).fetchall()
            if any(r['state']=='overdue' for r in rows):
                status='overdue'
            elif any(r['state']=='queued' for r in rows):
                waiting=[r for r in rows if r['state']=='queued']
                status='scheduled' if all(r['due_at'] and _date(r['due_at'])>clock() for r in waiting) else 'queued'
            elif rows and all(r['state']=='accepted' and r['sent_state'] in ('filed','skipped') for r in rows):
                status='finished'
            else:
                status='attention'
            db.execute('UPDATE batches SET status=? WHERE id=?',(status,batch['id']))


def _file_sent_rows(store,ids,transport,clock,report):
    """File stored copies only. This path never submits an SMTP message."""
    for mid in ids:
        row=_load(store,mid)
        if not row or row['state'] not in ('accepted','partial') or row['sent_state'] not in ('pending','uncertain','filing'):
            continue
        result=json.loads(row['result'])
        previous='uncertain' if row['sent_state']=='filing' else row['sent_state']
        try:
            batch,data,config,_=_validate(row)
            if config.get('sent_policy')=='none':
                result['sent_copy_detail']='No mailbox copy requested; the message remains in Sending history.'
                result['sent_copy_updated_at']=_stamp(clock)
                _change(store,mid,clock,sent_state='skipped',result=json.dumps(result))
                continue
            override=result.get('sent_filing_override',{})
            if override.get('policy')=='append':
                config=dict(config,sent_policy='append')
        except Exception:
            result['sent_copy_detail']='Saved message integrity check failed. Administrator review required.'
            _change(store,mid,clock,sent_state='uncertain',result=json.dumps(result))
            report['filing_uncertain']+=1
            continue
        _change(store,mid,clock,sent_state='filing')
        try:
            mail=transport(row['batch_id'],config)
            sent=mail.file_sent(row['raw'],data['message_id'],reconcile_only=previous=='uncertain')
            if sent not in ('filed','pending','uncertain') or previous=='uncertain' and sent=='pending':
                sent='uncertain'
            result['sent_copy_detail']=getattr(mail,'last_sent_detail','Sent copy '+sent)
        except Exception as exc:
            sent='uncertain'
            result['sent_copy_detail']=f'Sent filing stopped ({type(exc).__name__}); future attempts search only.'
        result['sent_copy_updated_at']=_stamp(clock)
        _change(store,mid,clock,sent_state=sent,result=json.dumps(result))
        report['filed' if sent=='filed' else 'filing_'+sent]+=1


def repair_sent_copies(store,message_ids,transport_factory=None,now=None):
    """Explicit filing-only repair using each message's original mailbox and folder."""
    ids=list(dict.fromkeys(message_ids))
    if not ids:
        raise ValueError('Select a delivered message with a missing Sent copy.')
    clock=(lambda: _date(now)) if now else (lambda: datetime.now(timezone.utc))
    report={'filed':0,'filing_pending':0,'filing_uncertain':0,'already_filed':0,'locked':False}
    factory=transport_factory or MailTransport
    transports={}
    def transport(batch_id,config):
        key=(batch_id,config['sent_policy'])
        if key not in transports:
            transports[key]=factory(dict(config))
        return transports[key]
    with _WorkerLock(store.root) as acquired:
        if not acquired:
            report['locked']=True
            return report
        validated=[]
        for mid in ids:
            row=_load(store,mid)
            if not row:
                raise ValueError('The selected saved message could not be found.')
            _,data,config,_=_validate(row)
            if config['mode']=='mock' or row['state'] not in ('accepted','partial'):
                raise ValueError('Only real messages already accepted by SMTP can have their Sent copies repaired.')
            if config.get('sent_policy')=='none':
                raise ValueError('A mailbox Sent copy was not requested for this message.')
            if not config.get('sent_folder'):
                raise ValueError('The original review has no Sent folder configured.')
            if row['sent_state']=='filed':
                report['already_filed']+=1
                continue
            if row['sent_state'] not in ('pending','uncertain','filing'):
                raise ValueError('This message is not awaiting a Sent copy.')
            validated.append(row)
        for row in validated:
            result=json.loads(row['result'])
            result.setdefault('sent_filing_override',{'policy':'append','requested_at':_stamp(clock),'reason':'Explicit repair of a missing Sent copy; SMTP is not repeated.'})
            _change(store,row['id'],clock,result=json.dumps(result))
        _file_sent_rows(store,[row['id'] for row in validated],transport,clock,report)
        _refresh_batches(store,clock)
    return report


def run_once(store, transport_factory=None, now=None):
    clock=(lambda: _date(now())) if callable(now) else (lambda: _date(now)) if now else (lambda: datetime.now(timezone.utc))
    report={k:0 for k in ('submitted','mock_submitted','live_submitted','accepted','partial','failed','uncertain','overdue','recovered','filed','filing_pending','filing_uncertain')}
    report['locked']=False
    transports={}
    factory=transport_factory or (lambda cfg: MockTransport(cfg) if cfg['mode']=='mock' else MailTransport(cfg))
    def transport(batch_id,config):
        key=(batch_id,config.get('sent_policy','append'))
        if key not in transports:
            transports[key]=factory(dict(config))
        return transports[key]
    with _WorkerLock(store.root) as acquired:
        if not acquired:
            report['locked']=True
            return report
        # No other worker is active while we hold the OS lock, so in-flight records are stale.
        with closing(store.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute("SELECT * FROM messages WHERE state='sending' OR sent_state='filing'").fetchall():
                result=json.loads(row['result'])
                state,sent_state=row['state'],row['sent_state']
                if state=='sending':
                    state='uncertain'
                    result['detail']='Worker stopped during submission. Reconcile this outcome before any new send.'
                    report['uncertain']+=1
                if sent_state=='filing':
                    sent_state='uncertain'
                    result['sent_copy_detail']='Worker stopped during filing; future attempts search only.'
                db.execute('UPDATE messages SET state=?,sent_state=?,result=?,updated_at=? WHERE id=?',(state,sent_state,json.dumps(result),_stamp(clock),row['id']))
                report['recovered']+=1
            candidates=[r['id'] for r in db.execute("SELECT id FROM messages WHERE state='queued' ORDER BY due_at,rowid")]
        for mid in candidates:
            row=_load(store,mid)
            if not row or row['state']!='queued' or row['batch_status'] not in ('queued','scheduled'):
                continue
            try:
                batch,data,config,recipients=_validate(row)
                due=_date(row['due_at'])
                if due>clock():
                    continue
                if clock()-due>timedelta(minutes=config['overdue_minutes']):
                    with closing(store.connect()) as db, db:
                        db.execute('BEGIN IMMEDIATE')
                        current=db.execute('SELECT m.state,b.status FROM messages m JOIN batches b ON b.id=m.batch_id WHERE m.id=?',(mid,)).fetchone()
                        if not current or current['state']!='queued' or current['status'] not in ('queued','scheduled'):
                            continue
                        count=db.execute("UPDATE messages SET state='overdue',updated_at=? WHERE batch_id=? AND state='queued'",(_stamp(clock),row['batch_id'])).rowcount
                        db.execute("UPDATE batches SET status='overdue' WHERE id=?",(row['batch_id'],))
                        report['overdue']+=count
                    continue
                with closing(store.connect()) as db:
                    last=db.execute("SELECT value FROM worker_state WHERE key='last_submission'").fetchone()
                if last:
                    delay=min(config['rate_seconds'],max(0,config['rate_seconds']-(clock()-_date(last['value'])).total_seconds()))
                    if delay:
                        time.sleep(delay)
            except Exception as exc:
                with closing(store.connect()) as db, db:
                    # Cancellation may have committed while validation ran.
                    count=db.execute("UPDATE messages SET state='failed',result=?,updated_at=? WHERE id=? AND state='queued' AND EXISTS (SELECT 1 FROM batches WHERE id=messages.batch_id AND status IN ('queued','scheduled'))",(json.dumps({'detail':'Queue validation failed: '+str(exc)}),_stamp(clock),mid)).rowcount
                report['failed']+=count
                continue
            # Recheck state and overdue threshold after pacing, then commit before entering SMTP.
            with closing(store.connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                current=db.execute('SELECT m.state,b.status FROM messages m JOIN batches b ON b.id=m.batch_id WHERE m.id=?',(mid,)).fetchone()
                if current['state']!='queued' or current['status'] not in ('queued','scheduled'):
                    continue
                if clock()-due>timedelta(minutes=config['overdue_minutes']):
                    count=db.execute("UPDATE messages SET state='overdue',updated_at=? WHERE batch_id=? AND state='queued'",(_stamp(clock),row['batch_id'])).rowcount
                    db.execute("UPDATE batches SET status='overdue' WHERE id=?",(row['batch_id'],))
                    report['overdue']+=count
                    continue
                started_at=_stamp(clock)
                db.execute("UPDATE messages SET state='sending',updated_at=?,result=? WHERE id=?",(started_at,json.dumps({'submission_started_at':started_at}),mid))
                db.execute("INSERT INTO worker_state VALUES('last_submission',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(_stamp(clock),))
            report['submitted']+=1
            report['mock_submitted' if config['mode']=='mock' else 'live_submitted']+=1
            try:
                outcome=transport(row['batch_id'],config).submit(row['raw'],data['from_address'],recipients)
                state=outcome.state
                accepted,rejected=list(outcome.accepted),dict(outcome.rejected)
                expected=set(recipients)
                if state not in ('accepted','partial','failed','uncertain') or not set(accepted).issubset(expected) or not set(rejected).issubset(expected) or set(accepted)&set(rejected):
                    raise ValueError('Inconsistent transport result')
                if state=='accepted' and (set(accepted)!=expected or rejected):
                    state='partial' if accepted and set(accepted)|set(rejected)==expected else 'uncertain'
                if state=='partial' and (not accepted or not rejected or set(accepted)|set(rejected)!=expected):
                    state='uncertain'
                result={'accepted':accepted,'rejected':rejected,'detail':outcome.detail,'submission_started_at':started_at,'submission_finished_at':_stamp(clock),'submission_state':state}
                if state=='uncertain':
                    result['rcpt_accepted_before_uncertain_data']=accepted
                    result['accepted']=[]
            except Exception as exc:
                state='uncertain'
                result={'detail':f'Submission stopped ({type(exc).__name__}); reconcile before any new send.','accepted':[],'rejected':{},'submission_state':'uncertain'}
            if config.get('sent_policy')=='none':
                sent_state='skipped'
                result['sent_copy_detail']='No mailbox copy requested; the message remains in Sending history.'
            else:
                sent_state='pending' if state in ('accepted','partial') else 'none'
            _change(store,mid,clock,state=state,sent_state=sent_state,result=json.dumps(result))
            report[state]+=1
        # SMTP and IMAP are independent: no path below calls submit().
        with closing(store.connect()) as db:
            ids=[r['id'] for r in db.execute("SELECT id FROM messages WHERE state IN ('accepted','partial') AND sent_state IN ('pending','uncertain') ORDER BY rowid")]
        _file_sent_rows(store,ids,transport,clock,report)
        _refresh_batches(store,clock)
    return report
