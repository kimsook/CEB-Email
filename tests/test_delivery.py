import json
import multiprocessing
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest
from ceb_emailer.delivery import _WorkerLock, repair_sent_copies, run_once
from ceb_emailer.mail import Submission
from ceb_emailer.service import Service
from ceb_emailer.storage import Store


class FakeTransport:
    def __init__(self,state='accepted',filings=None):
        self.state=state
        self.calls=[]
        self.filing_calls=[]
        self.filings=list(filings or ['filed'])
        self.last_sent_detail='Mocked filing result'
        self.on_submit=None
    def submit(self,raw,envelope_from,recipients):
        self.calls.append((raw,envelope_from,recipients))
        if self.on_submit:
            self.on_submit()
        if self.state=='raise':
            raise TimeoutError('no server response')
        if self.state=='partial':
            return Submission('partial',recipients[:1],{a:'550 rejected' for a in recipients[1:]},'Some rejected')
        if self.state=='failed':
            return Submission('failed',[],{a:'550 refused' for a in recipients},'Refused')
        return Submission(self.state,recipients,{},'Mocked '+self.state)
    def file_sent(self,raw,message_id,*,reconcile_only=False):
        self.filing_calls.append(reconcile_only)
        return self.filings.pop(0) if self.filings else 'filed'


@pytest.fixture
def prepared(tmp_path):
    svc=Service(Store(tmp_path/'data'))
    svc.seed_demo()
    svc.save_settings({'rate_seconds':0})
    batch=svc.prepare_batch(['DEMO-001'],'Subject','Hello {customer_name}')
    svc.approve_batch(batch['id'],batch['review_digest'])
    return svc,batch


def current(svc,batch):
    return svc.get_batch(batch['id'])['messages'][0]


def test_submit_committed_once_across_restart(prepared):
    svc,batch=prepared
    fake=FakeTransport()
    def verify():
        assert current(svc,batch)['state']=='sending'
    fake.on_submit=verify
    assert run_once(svc.store,lambda c:fake)['accepted']==1
    assert current(svc,batch)['sent_state']=='filed'
    run_once(Store(svc.store.root),lambda c:fake)
    assert len(fake.calls)==1


@pytest.mark.parametrize('state',['partial','uncertain','raise','failed'])
def test_no_automatic_resubmit_for_failure_states(prepared,state):
    svc,batch=prepared
    fake=FakeTransport(state)
    run_once(svc.store,lambda c:fake)
    msg=current(svc,batch)
    assert msg['state']==('uncertain' if state=='raise' else state)
    if state=='partial':
        assert msg['result']['accepted']==['harbour@example.com']
        assert len(msg['result']['rejected'])==2
        assert msg['sent_state']=='filed'
    else:
        assert not fake.filing_calls
    run_once(svc.store,lambda c:fake)
    assert len(fake.calls)==1


def test_success_then_filing_failure_retries_only_imap(prepared):
    svc,batch=prepared
    fake=FakeTransport(filings=['pending','filed'])
    run_once(svc.store,lambda c:fake)
    assert current(svc,batch)['state']=='accepted'
    assert current(svc,batch)['sent_state']=='pending'
    run_once(svc.store,lambda c:fake)
    assert len(fake.calls)==1
    assert fake.filing_calls==[False,False]


def test_ambiguous_filing_retries_search_only(prepared):
    svc,batch=prepared
    fake=FakeTransport(filings=['uncertain','uncertain','filed'])
    run_once(svc.store,lambda c:fake)
    run_once(svc.store,lambda c:fake)
    run_once(svc.store,lambda c:fake)
    assert len(fake.calls)==1
    assert fake.filing_calls==[False,True,True]


@pytest.fixture
def delivered_pending(tmp_path):
    svc=Service(Store(tmp_path/'data'))
    svc.seed_demo()
    customer=svc.customers()[0]
    svc.save_settings({'mode':'live_test','sent_folder':'Sent','sent_policy':'provider','rate_seconds':0,'allowlist':customer['to']+customer['cc']+customer['bcc']})
    batch=svc.prepare_batch(['DEMO-001'],'Delivered test','Fictional test only',dummy=True)
    svc.approve_batch(batch['id'],batch['review_digest'])
    fake=FakeTransport(filings=['pending'])
    assert run_once(svc.store,lambda cfg:fake)['live_submitted']==1
    assert current(svc,batch)['sent_state']=='pending'
    return svc,batch


def test_sent_repair_never_submits_and_keeps_original_account_and_snapshot(delivered_pending):
    svc,batch=delivered_pending
    before=current(svc,batch)
    with svc.store.connect() as db:
        frozen=db.execute('SELECT data FROM batches WHERE id=?',(batch['id'],)).fetchone()['data']
        raw=db.execute('SELECT raw FROM messages WHERE id=?',(before['id'],)).fetchone()['raw']
    queued=svc.prepare_batch(['DEMO-001'],'Another queued test','Must not be submitted by repair',dummy=True)
    svc.approve_batch(queued['id'],queued['review_digest'])
    svc.save_settings({'username':'other@example.net','from_address':'other@example.net','sent_folder':'Different Sent'})
    seen=[]
    fake=FakeTransport()
    def factory(cfg):
        seen.append(cfg)
        return fake
    result=repair_sent_copies(svc.store,[before['id']],factory)
    assert result['filed']==1 and not result['locked']
    assert fake.calls==[] and fake.filing_calls==[False]
    assert seen[0]['username']==batch['config']['username']
    assert seen[0]['sent_folder']=='Sent' and seen[0]['sent_policy']=='append'
    after=current(svc,batch)
    assert after['state']=='accepted' and after['sent_state']=='filed'
    for key in ('accepted','rejected','detail','submission_state','submission_started_at','submission_finished_at'):
        assert after['result'][key]==before['result'][key]
    assert after['result']['sent_filing_override']['policy']=='append'
    assert current(svc,queued)['state']=='queued'
    with svc.store.connect() as db:
        assert db.execute('SELECT data FROM batches WHERE id=?',(batch['id'],)).fetchone()['data']==frozen
        assert db.execute('SELECT raw FROM messages WHERE id=?',(before['id'],)).fetchone()['raw']==raw
    again=repair_sent_copies(svc.store,[before['id']],factory)
    assert again['already_filed']==1 and fake.filing_calls==[False]


def test_sent_repair_uncertain_append_is_never_repeated(delivered_pending):
    svc,batch=delivered_pending
    message=current(svc,batch)
    fake=FakeTransport(filings=['uncertain','pending','filed'])
    assert repair_sent_copies(svc.store,[message['id']],lambda cfg:fake)['filing_uncertain']==1
    # Even a transport's pending result must not remove the search-only hold.
    assert repair_sent_copies(svc.store,[message['id']],lambda cfg:fake)['filing_uncertain']==1
    assert current(svc,batch)['sent_state']=='uncertain'
    assert repair_sent_copies(svc.store,[message['id']],lambda cfg:fake)['filed']==1
    assert fake.calls==[] and fake.filing_calls==[False,True,True]


def test_crash_during_sent_repair_recovers_by_search_only(delivered_pending):
    svc,batch=delivered_pending
    message=current(svc,batch)
    fake=FakeTransport()
    def crash(*args,**kwargs):
        assert current(svc,batch)['sent_state']=='filing'
        raise SystemExit('Simulated crash after APPEND')
    fake.file_sent=crash
    with pytest.raises(SystemExit):
        repair_sent_copies(svc.store,[message['id']],lambda cfg:fake)
    after=current(svc,batch)
    assert after['sent_state']=='filing' and after['result']['sent_filing_override']['policy']=='append'
    recovered=FakeTransport(filings=['filed'])
    assert run_once(svc.store,lambda cfg:recovered)['filed']==1
    assert recovered.calls==[] and recovered.filing_calls==[True]


@pytest.mark.parametrize('state',['review','queued','failed','uncertain'])
def test_sent_repair_rejects_messages_without_smtp_acceptance(delivered_pending,state):
    svc,batch=delivered_pending
    message=current(svc,batch)
    with svc.store.connect() as db:
        db.execute('UPDATE messages SET state=? WHERE id=?',(state,message['id']))
    fake=FakeTransport()
    with pytest.raises(ValueError,match='already accepted'):
        repair_sent_copies(svc.store,[message['id']],lambda cfg:fake)
    assert not fake.calls and not fake.filing_calls
    assert 'sent_filing_override' not in current(svc,batch)['result']


def test_sent_repair_rejects_tampered_snapshot(delivered_pending):
    svc,batch=delivered_pending
    message=current(svc,batch)
    with svc.store.connect() as db:
        db.execute('UPDATE messages SET raw=? WHERE id=?',(b'tampered',message['id']))
    fake=FakeTransport()
    with pytest.raises(ValueError,match='integrity'):
        repair_sent_copies(svc.store,[message['id']],lambda cfg:fake)
    assert not fake.calls and not fake.filing_calls


def test_sent_repair_excludes_another_worker(delivered_pending):
    svc,batch=delivered_pending
    fake=FakeTransport()
    with _WorkerLock(svc.store.root) as acquired:
        assert acquired
        assert repair_sent_copies(svc.store,[current(svc,batch)['id']],lambda cfg:fake)['locked']
    assert not fake.calls and not fake.filing_calls


def test_normal_worker_retains_sent_repair_override_after_pending_result(delivered_pending):
    svc,batch=delivered_pending
    message=current(svc,batch)
    pending=FakeTransport(filings=['pending'])
    assert repair_sent_copies(svc.store,[message['id']],lambda cfg:pending)['filing_pending']==1
    seen=[]
    fake=FakeTransport()
    def factory(cfg):
        seen.append(cfg['sent_policy'])
        return fake
    assert run_once(svc.store,factory)['filed']==1
    assert seen==['append'] and fake.calls==[]
    assert svc.get_batch(batch['id'])['config']['sent_policy']=='provider'


def test_crash_recovery_does_not_repeat_smtp(prepared):
    svc,batch=prepared
    with svc.store.connect() as db:
        db.execute("UPDATE messages SET state='sending' WHERE batch_id=?",(batch['id'],))
    fake=FakeTransport()
    assert run_once(svc.store,lambda c:fake)['recovered']==1
    assert current(svc,batch)['state']=='uncertain'
    assert not fake.calls


def test_crash_during_filing_searches_only(prepared):
    svc,batch=prepared
    with svc.store.connect() as db:
        db.execute("UPDATE messages SET state='accepted',sent_state='filing' WHERE batch_id=?",(batch['id'],))
    fake=FakeTransport()
    run_once(svc.store,lambda c:fake)
    assert not fake.calls
    assert fake.filing_calls==[True]


def test_due_and_overdue_require_review(prepared):
    svc,batch=prepared
    fake=FakeTransport()
    future=datetime.now(timezone.utc)+timedelta(days=1)
    with svc.store.connect() as db:
        db.execute('UPDATE messages SET due_at=?',(future.isoformat(),))
        db.execute("UPDATE batches SET due_at=?,status='scheduled'",(future.isoformat(),))
    run_once(svc.store,lambda c:fake)
    assert not fake.calls
    run_once(svc.store,lambda c:fake,now=future+timedelta(minutes=61))
    assert current(svc,batch)['state']=='overdue'
    run_once(svc.store,lambda c:fake)
    assert not fake.calls
    svc.reapprove_overdue(batch['id'],batch['review_digest'])
    run_once(svc.store,lambda c:fake)
    assert len(fake.calls)==1


def hold_lock(root,ready,release):
    with _WorkerLock(root) as acquired:
        ready.put(acquired)
        release.wait(15)


def test_cross_process_lock_excludes_worker(prepared):
    svc,batch=prepared
    context=multiprocessing.get_context('spawn')
    ready,release=context.Queue(),context.Event()
    process=context.Process(target=hold_lock,args=(svc.store.root,ready,release))
    process.start()
    try:
        assert ready.get(timeout=10)
        fake=FakeTransport()
        assert run_once(svc.store,lambda c:fake)['locked']
        assert not fake.calls
        assert current(svc,batch)['state']=='queued'
    finally:
        release.set()
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join()
    assert process.exitcode==0


def test_worker_subprocess_without_desktop(prepared):
    svc,batch=prepared
    result=subprocess.run([sys.executable,'-m','ceb_emailer','--worker','--once','--data-dir',str(svc.store.root)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)['accepted']==1
    assert current(svc,batch)['sent_state']=='filed'


def test_cancelled_and_unapproved_never_submitted(prepared):
    svc,batch=prepared
    svc.cancel_batch(batch['id'])
    svc.prepare_batch(['DEMO-002'],'Unapproved','Body')
    fake=FakeTransport()
    run_once(svc.store,lambda c:fake)
    assert not fake.calls


def test_rate_persists_between_items(prepared,monkeypatch):
    svc,batch=prepared
    svc.cancel_batch(batch['id'])
    svc.save_settings({'rate_seconds':5})
    batch=svc.prepare_batch(['DEMO-001','DEMO-002'],'Subject','Body')
    svc.approve_batch(batch['id'],batch['review_digest'])
    now=[datetime.now(timezone.utc)]
    sleeps=[]
    def advance(delay):
        sleeps.append(delay)
        now[0]+=timedelta(seconds=delay)
    monkeypatch.setattr('ceb_emailer.delivery.time.sleep',advance)
    fake=FakeTransport()
    run_once(svc.store,lambda c:fake,now=lambda:now[0])
    assert sleeps==[5]
    assert len(fake.calls)==2


def test_scheduled_batch_runs_in_separate_worker_without_window(tmp_path):
    svc=Service(Store(tmp_path/'scheduled data with spaces'))
    svc.seed_demo()
    svc.save_settings({'rate_seconds':0})
    batch=svc.prepare_batch(['DEMO-003'],'Scheduled dummy','Body')
    due=datetime.now(timezone.utc)+timedelta(seconds=1)
    svc.approve_batch(batch['id'],batch['review_digest'],due)
    assert svc.get_batch(batch['id'])['status']=='scheduled'
    time.sleep(1.1)
    result=subprocess.run([sys.executable,'-m','ceb_emailer','--worker','--once','--data-dir',str(svc.store.root)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)['accepted']==1
    assert current(svc,batch)['sent_state']=='filed'
    assert svc.get_batch(batch['id'])['approvals'][0]['action']=='schedule'


def test_cancel_during_rate_wait_does_not_send(prepared,monkeypatch):
    svc,batch=prepared
    svc.cancel_batch(batch['id'])
    svc.save_settings({'rate_seconds':5})
    batch=svc.prepare_batch(['DEMO-001','DEMO-002'],'Subject','Body')
    svc.approve_batch(batch['id'],batch['review_digest'])
    def cancel(delay):
        svc.cancel_batch(batch['id'])
    monkeypatch.setattr('ceb_emailer.delivery.time.sleep',cancel)
    fake=FakeTransport()
    run_once(svc.store,lambda c:fake)
    assert len(fake.calls)==1
    assert svc.get_batch(batch['id'])['messages'][1]['state']=='cancelled'


def test_changed_envelope_is_blocked_even_if_raw_unchanged(prepared):
    svc,batch=prepared
    with svc.store.connect() as db:
        row=db.execute('SELECT id,data FROM messages').fetchone()
        message=json.loads(row['data'])
        message['bcc']=['unreviewed@example.com']
        db.execute('UPDATE messages SET data=? WHERE id=?',(json.dumps(message),row['id']))
    fake=FakeTransport()
    run_once(svc.store,lambda c:fake)
    assert not fake.calls
    assert current(svc,batch)['state']=='failed'


def test_reapprove_does_not_reset_previously_accepted_messages(prepared):
    svc,batch=prepared
    svc.cancel_batch(batch['id'])
    batch=svc.prepare_batch(['DEMO-001','DEMO-002'],'Subject','Body')
    svc.approve_batch(batch['id'],batch['review_digest'])
    first,second=batch['messages']
    with svc.store.connect() as db:
        db.execute("UPDATE messages SET state='partial',sent_state='filed',result=? WHERE id=?",(json.dumps({'accepted':['harbour@example.com'],'rejected':{'books@example.com':'550'}}),first['id']))
        db.execute("UPDATE messages SET state='overdue' WHERE id=?",(second['id'],))
        db.execute("UPDATE batches SET status='overdue' WHERE id=?",(batch['id'],))
    svc.reapprove_overdue(batch['id'],batch['review_digest'])
    restored=svc.get_batch(batch['id'])
    assert restored['messages'][0]['state']=='partial'
    assert restored['messages'][0]['result']['accepted']==['harbour@example.com']
    assert restored['messages'][1]['state']=='queued'
