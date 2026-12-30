import copy
import os
import threading

import pytest

from db import MigrationDB
import verification_repairs as R
import verify_sample as V


def blank(difference=True):
    r = V.Verifier._blank()
    r.update(checked=1, identical=0 if difference else 1, scopeVersion=2, coverageComplete=True)
    if difference:
        r['differences'] = [{'source': 's', 'target': 't', 'diffs': ['labels added on the target: INBOX']}]
    return r


def store(db, user='u@src', difference=True):
    V.save_user_results(db, {'users': {user: {'gmail': blank(difference)}}})


def test_backfill_is_opt_in_and_includes_historical_incomplete(db):
    store(db)
    db.save_user_verification('other@src', 'contacts', 'INCOMPLETE', 0, 0, None, {})
    assert R.due_users(db) == []
    R.enable(db)
    assert R.due_users(db) == ['other@src', 'u@src']


def test_same_finding_does_not_retry_when_timestamp_changes(db, monkeypatch):
    R.enable(db)
    store(db)
    key = R._key(db, 'u@src')
    assert R._claim(db, 'u@src', key)
    R._finish(db, 'u@src', [key], 'NEEDS_ATTENTION', 'unsupported')
    monkeypatch.setattr('db.utc_now', lambda: '2099-01-01T00:00:00Z')
    store(db)
    assert R._key(db, 'u@src') == key
    assert R.due_users(db) == []


def test_interrupted_repair_is_recoverable_but_live_owner_is_not(db, monkeypatch):
    R.enable(db)
    store(db)
    key = R._key(db, 'u@src')
    assert R._claim(db, 'u@src', key)
    assert R.due_users(db) == []
    monkeypatch.setattr(R, '_alive', lambda pid: False)
    assert R.due_users(db) == ['u@src']
    assert R._claim(db, 'u@src', key)


def test_claim_is_atomic_between_connections(tmp_path):
    path = str(tmp_path / 'claims.db')
    d1, d2 = MigrationDB(path), MigrationDB(path)
    R.enable(d1)
    store(d1)
    key = R._key(d1, 'u@src')
    barrier = threading.Barrier(2)
    def claim(d):
        barrier.wait()
        return R._claim(d, 'u@src', key)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, [d1, d2]))
    assert sorted(results) == [False, True]
    d1.close(); d2.close()


def test_recheck_must_prove_identical_before_verified(db, settings, monkeypatch):
    R.enable(db)
    calls = []
    monkeypatch.setattr(R, 'scoped_repair', lambda *args: {'gmail_labels': {'candidates': 1}})
    fresh = {'users': {'u@src': {'gmail': blank(False)}}, 'verdict': 'IDENTICAL', 'reasons': [], 'evidence': []}
    def recheck(auth, d, st, users, services, retry, progress, limit):
        calls.append((users, services, limit))
        return fresh
    monkeypatch.setattr(V, 'run', recheck)
    got = R.finished_user(None, db, settings, 'u@src', {'gmail': blank()}, 25, lambda f:f, lambda m:None)
    assert got["users"] == fresh["users"] and got["verdict"] == "IDENTICAL"
    assert got["recheckedServices"] == ["gmail"]
    assert calls == [(['u@src'], ('gmail',), 25)]
    assert db.conn.execute('SELECT state FROM verification_repairs').fetchone()[0] == 'VERIFIED'
    assert db.user_verifications()[0]['verdict'] == 'IDENTICAL'


def test_remaining_differences_and_recheck_errors_do_not_loop(db, settings, monkeypatch):
    R.enable(db)
    monkeypatch.setattr(R, 'scoped_repair', lambda *args: {'gmail_labels': {'candidates': 1}})
    def fail(*args):
        raise RuntimeError('recheck unavailable')
    monkeypatch.setattr(V, 'run', fail)
    assert R.finished_user(None, db, settings, 'u@src', {'gmail': blank()}, None, lambda f:f, lambda m:None) is None
    assert R.due_users(db) == []
    assert db.conn.execute('SELECT state FROM verification_repairs').fetchone()[0] == 'ERROR'


def test_unsupported_findings_are_recorded_without_expensive_second_check(db, settings, monkeypatch):
    R.enable(db)
    monkeypatch.setattr(R, 'scoped_repair', lambda *args: {})
    monkeypatch.setattr(V, 'run', lambda *args: pytest.fail('no repair means no second full check'))
    R.finished_user(None, db, settings, 'u@src', {'tasks': blank()}, None, lambda f:f, lambda m:None)
    assert R.due_users(db) == []
    assert db.conn.execute('SELECT state FROM verification_repairs').fetchone()[0] == 'NEEDS_ATTENTION'


def test_scoped_repair_passes_user_and_service_filters(db, settings, monkeypatch):
    import repair, retry_failed
    calls = []
    monkeypatch.setattr(repair, 'retry_failed_contact_names', lambda *a, **kw: calls.append(('contacts',kw)) or {})
    monkeypatch.setattr(retry_failed, 'retry', lambda *a, **kw: calls.append(('retry',kw)) or {})
    monkeypatch.setattr(repair, 'repair_verified_gmail_labels', lambda a,d,s,r,**kw: calls.append(('labels',r)) or {})
    R.scoped_repair(None, db, settings, 'only@src', {'gmail': blank(), 'contacts': blank()})
    assert calls[0][1]['users'] == {'only@src'}
    assert calls[1][1]['users'] == {'only@src'}
    assert calls[1][1]['item_types'] == ('message','draft')
    assert set(calls[2][1]['users']) == {'only@src'}


def test_move_mode_blocks_source_mutating_repair(db, settings, monkeypatch):
    settings.transfer_mode = 'move'
    import retry_failed
    monkeypatch.setattr(retry_failed, 'retry', lambda *a,**kw: pytest.fail('must not retry a move'))
    assert 'blocked' in R.scoped_repair(None, db, settings, 'u@src', {'gmail': blank()})


def test_finished_user_callback_runs_before_slower_user_finishes(db, settings, monkeypatch):
    for user in ('fast@src','slow@src'):
        db.conn.execute('INSERT INTO identity_map(source_email,target_email) VALUES(?,?)', (user,user.replace('src','tgt')))
    db.conn.commit()
    callback_done = threading.Event()
    monkeypatch.setenv('VERIFY_WORKERS','2')
    def tasks(self):
        if self.src_user == 'slow@src':
            assert callback_done.wait(3), 'fast user must be handled before waiting for the whole job'
        return blank(False)
    monkeypatch.setattr(V.Verifier,'tasks',tasks)
    def on_user(user, per):
        if user == 'fast@src':
            callback_done.set()
    report=V.run(None,db,settings,['fast@src','slow@src'],('tasks',),progress=lambda m:None,on_user=on_user)
    assert report['verdict'] == 'IDENTICAL'


def test_backfill_waits_for_admission_and_uses_fresh_full_verification(db, settings, monkeypatch):
    import api_server as api
    R.enable(db)
    store(db)
    monkeypatch.setattr(api.accounts_auth,'list_accounts',lambda:[{'id':5}])
    monkeypatch.setattr(api,'_account_db_path',lambda aid:settings.db_path)
    monkeypatch.setattr(api.job_queue,'waiting',lambda:[])
    monkeypatch.setattr(api,'_REPAIR_THREADS',{})
    launches=[]
    monkeypatch.setattr(api.job_admission,'try_admit',lambda *a:(False,'busy'))
    monkeypatch.setattr(api,'_start_admitted',lambda *a:launches.append(a) or (True,'started'))
    api._dispatch_verification_repairs()
    assert not launches
    monkeypatch.setattr(api.job_admission,'try_admit',lambda *a:(True,''))
    api._dispatch_verification_repairs()
    argv,aid,name,env=launches[0]
    assert aid == 5 and name == 'verify'
    assert argv[-2:] == ['--user','u@src']
    assert '--repair-after-user' in argv and '--limit' not in argv


def test_an_approved_migration_starts_no_repair(db, settings, monkeypatch):
    """Approval means finished: the backlog dispatcher still started verify-and-repair runs on approved accounts
    (account 5 kept repairs on after its approval; lesson 130)."""
    import api_server as api
    import lifecycle
    R.enable(db)
    store(db)
    monkeypatch.setattr(api.accounts_auth,'list_accounts',lambda:[{'id':9105}])
    monkeypatch.setattr(api,'_account_db_path',lambda aid:settings.db_path)
    monkeypatch.setattr(api.job_queue,'waiting',lambda:[])
    monkeypatch.setattr(api,'_REPAIR_THREADS',{})
    monkeypatch.setattr(api.job_admission,'try_admit',lambda *a:(True,''))
    launches=[]
    monkeypatch.setattr(api,'_start_admitted',lambda *a:launches.append(a) or (True,'started'))
    lifecycle.approve(9105, "boss")
    try:
        api._dispatch_verification_repairs()
        assert not launches
    finally:
        lifecycle.undo(9105)
    api._dispatch_verification_repairs()
    assert launches and launches[0][1] == 9105


def test_a_user_left_only_with_accepted_differences_starts_no_repair(db, settings, monkeypatch):
    """infinexcreation.com, 26 Dec 2026: rohanbhandari@'s one finding was the accepted relinked-Sheet tab; the
    dispatcher still started a repair that wrote nothing, read INCOMPLETE and was checked again (lesson 134)."""
    import api_server as api
    R.enable(db)
    store(db)
    with db.write() as conn:
        conn.execute("UPDATE verification_repair_queue SET issue='drive.form_relinked' WHERE source_user='u@src'")
    monkeypatch.setattr(api.accounts_auth,'list_accounts',lambda:[{'id':9106}])
    monkeypatch.setattr(api,'_account_db_path',lambda aid:settings.db_path)
    monkeypatch.setattr(api.job_queue,'waiting',lambda:[])
    monkeypatch.setattr(api,'_REPAIR_THREADS',{})
    monkeypatch.setattr(api.job_admission,'try_admit',lambda *a:(True,''))
    launches=[]
    monkeypatch.setattr(api,'_start_admitted',lambda *a:launches.append(a) or (True,'started'))
    assert db.conn.execute("SELECT COUNT(*) FROM verification_repair_queue WHERE source_user='u@src'").fetchone()[0]
    api._dispatch_verification_repairs()
    assert not launches
    with db.write() as conn:
        conn.execute("UPDATE verification_repair_queue SET issue='gmail.labels' WHERE source_user='u@src'")
    api._dispatch_verification_repairs()
    assert launches


def test_operator_queue_takes_priority_over_backfill(monkeypatch):
    import api_server as api
    monkeypatch.setattr(api.job_queue,'waiting',lambda:[{'id':1}])
    monkeypatch.setattr(api.accounts_auth,'list_accounts',lambda:pytest.fail('backfill must wait'))
    api._dispatch_verification_repairs()


def test_stop_exits_api_reads_instead_of_collecting_false_errors(db, settings, monkeypatch):
    import resilience
    monkeypatch.setattr(resilience,'shutdown_requested',lambda:True)
    v=V.Verifier(None,db,settings,'u@src','u@tgt')
    with pytest.raises(V.VerificationCancelled):
        v._x(lambda:pytest.fail('must stop before next Google call'))


def test_interrupted_repair_closes_run_and_can_resume_after_explicit_launch(db, settings, monkeypatch):
    R.enable(db)
    def stop(*args):
        raise V.VerificationCancelled()
    monkeypatch.setattr(R,'scoped_repair',stop)
    with pytest.raises(V.VerificationCancelled):
        R.finished_user(None,db,settings,'u@src',{'gmail':blank()},None,lambda f:f,lambda m:None)
    assert db.conn.execute('SELECT finished_at FROM repair_runs').fetchone()[0]
    assert R.due_users(db) == ['u@src']
    R.pause(db)
    assert R.due_users(db) == []
    R.enable(db, operator=True)          # the explicit launch the test is about
    assert R.due_users(db) == ['u@src']


def test_partial_service_repair_does_not_hide_other_historical_findings(db, settings, monkeypatch):
    R.enable(db)
    V.save_user_results(db,{'users':{'u@src':{'drive':blank()}}})
    monkeypatch.setattr(R,'scoped_repair',lambda *args:{'gmail_labels':{'candidates':1}})
    fresh={'users':{'u@src':{'gmail':blank(False)}},'verdict':'IDENTICAL','reasons':[],'evidence':[]}
    monkeypatch.setattr(V,'run',lambda *args:fresh)
    R.finished_user(None,db,settings,'u@src',{'gmail':blank()},1,lambda f:f,lambda m:None)
    assert R.due_users(db)==['u@src'], 'older Drive differences still need a full backfill check'


def test_backfill_leaves_an_account_alone_while_an_ab_runs_on_it(db, settings, monkeypatch, tmp_path):
    """The A/B is not an admitted job, so between its steps the account looked idle and the
    backlog verifier repaired (copied mail into) the user under test mid-comparison."""
    import json
    import os
    import api_server as api
    path = tmp_path / "ab_progress.json"

    def progress(**kw):
        path.write_text(json.dumps({"running": True, "pid": os.getpid(), **kw}))
    progress(accountId=5)
    assert api._ab_running_for(5, str(path)) and not api._ab_running_for(6, str(path))
    progress()                                  # written before it carried an account: all held back
    assert api._ab_running_for(6, str(path))
    path.write_text(json.dumps({"running": True, "pid": 2 ** 22 - 3, "accountId": 5}))
    assert not api._ab_running_for(5, str(path))            # a killed run holds nothing
    path.write_text(json.dumps({"running": False, "pid": os.getpid(), "accountId": 5}))
    assert not api._ab_running_for(5, str(path))
    R.enable(db)
    store(db)
    monkeypatch.setattr(api.accounts_auth, 'list_accounts', lambda: [{'id': 5}])
    monkeypatch.setattr(api, '_account_db_path', lambda aid: settings.db_path)
    monkeypatch.setattr(api.job_queue, 'waiting', lambda: [])
    monkeypatch.setattr(api, '_REPAIR_THREADS', {})
    monkeypatch.setattr(api, '_ab_running_for', lambda aid: True)
    monkeypatch.setattr(api.job_admission, 'try_admit', lambda *a: pytest.fail('must not even ask'))
    api._dispatch_verification_repairs()



def test_a_message_held_by_the_fixed_404_link_check_triggers_the_missing_mail_repair(db, settings, monkeypatch):
    """info@ (account 3): 168 messages held on 30 Oct by a link check fixed on 31 Oct sat as FAILED_SPLIT for a
    week because the repair written for them took the error but the trigger in scoped_repair did not list it."""
    import repair, retry_failed
    called = []
    monkeypatch.setattr(repair, 'repair_verified_missing_mail', lambda *a, **kw: called.append(1) or {})
    monkeypatch.setattr(retry_failed, 'retry', lambda *a, **kw: {})
    monkeypatch.setattr(repair, 'repair_verified_gmail_labels', lambda *a, **kw: {})
    per = {'gmail': dict(blank(), notCopied=[{'type': 'message', 'id': 'm1',
                                              'error': 'Pre-delivery link scan: HTTP 404 (notFound): <HttpError 404 ...>'}])}
    R.scoped_repair(None, db, settings, 'u@src', per)
    assert called


def test_which_held_mail_the_repair_may_deliver():
    import repair
    ok = lambda err, **k: repair.repairable_mail_item({'type': 'message', 'id': 'm', 'error': err, **k})
    assert ok('Pre-delivery link scan: HTTP 404 (notFound): ...')
    assert ok('Multipart body has no readable parts')
    assert ok('', status='UNMAPPED_SOURCE')
    assert not ok('Existing destination Message-ID has different content; manual review required')
    # that link's owner is not migrated yet: delivering now would leave it pointing at the source
    assert not ok('Pre-delivery link scan: Unresolved Drive link mapping: abc')
    assert not repair.repairable_mail_item({'type': 'draft', 'id': 'd', 'error': 'Missing Message-ID'})


def test_finished_user_preserves_pause_without_claim_or_target_inspection(db, settings, monkeypatch):
    R.pause(db)
    monkeypatch.setattr(R, 'reconcile_target_copies', lambda *a: pytest.fail('target read during paused repair'))
    monkeypatch.setattr(R, '_claim', lambda *a: pytest.fail('paused repair claimed'))
    monkeypatch.setattr(R, 'scoped_repair', lambda *a: pytest.fail('paused repair executed'))
    messages = []
    assert R.finished_user(None, db, settings, 'u@src', {'gmail': blank()}, None,
                           lambda f: f, messages.append) is None
    assert not R.enabled(db)
    assert db.conn.execute('select count(*) from repair_runs').fetchone()[0] == 0
    assert any('paused' in line for line in messages)


def test_pause_during_readonly_inspection_prevents_claim(db, settings, monkeypatch):
    R.enable(db, operator=True)
    def inspect(*args):
        R.pause(db)
        return 0
    monkeypatch.setattr(R, 'reconcile_target_copies', inspect)
    monkeypatch.setattr(R, '_claim', lambda *a: pytest.fail('claimed after pause'))
    assert R.finished_user(None, db, settings, 'u@src', {'gmail': blank()}, None,
                           lambda f: f, lambda s: None) is None
    assert db.conn.execute('select count(*) from repair_runs').fetchone()[0] == 0


def test_claim_does_not_admit_a_paused_policy(db):
    R.enable(db, operator=True)
    R.pause(db)
    assert R._claim(db, 'u@src', 'key') is False
    assert db.conn.execute('select count(*) from verification_repairs').fetchone()[0] == 0


def test_a_scoped_repair_is_seen_as_handled(db):
    """P3.7 run 14: a --scope-to-findings repair keyed only calendar; due_users keyed every service, never
    matched, and c04 was re-verified every minute for hours."""
    R.enable(db)
    V.save_user_results(db, {'users': {'u@src': {'gmail': blank(False), 'calendar': blank(True)}}})
    key = R._key(db, 'u@src', {'calendar': {}})
    assert R._claim(db, 'u@src', key)
    R._finish(db, 'u@src', [key], 'NEEDS_ATTENTION', 'unsupported')
    assert R.due_users(db) == []


def test_a_repair_an_operator_asked_for_runs_while_automatic_repair_is_paused(db, settings, monkeypatch):
    """VM, 28 Nov 2026: every campaign error act read "found but not fixed" -- the account's paused policy also
    blocked the repair its own One-to-one request asked for. The pause still stops what nobody asked for."""
    R.pause(db)
    ran = []
    monkeypatch.setattr(R, 'reconcile_target_copies', lambda *a: 0)
    monkeypatch.setattr(R, 'scoped_repair', lambda *a, **k: ran.append(a[3]) or {})
    per = {'gmail': {**blank(), 'verdict': 'DIFFERENCES', 'differences': [{'item': 'm1', 'diffs': ['labels added']}]}}
    R.finished_user(None, db, settings, 'u@src', per, None, lambda f: f, lambda s: None)
    assert ran == []                                                     # automatic: the pause holds
    R.finished_user(None, db, settings, 'u@src', per, None, lambda f: f, lambda s: None, requested=True)
    assert ran == ['u@src'] and not R.enabled(db)                         # asked for: it runs; the pause stays


def test_a_recopied_contact_or_task_list_counts_as_a_repair_and_is_rechecked(db, settings, monkeypatch):
    """err:contacts.missing_on_target, err:tasks.list_missing (VM, 28 Nov 2026): recopy_gone put the deleted contact
    back, yet the run read "no supported repair applies", rechecked nothing and left its own check stale."""
    R.enable(db)
    calls = []
    monkeypatch.setattr(R, 'scoped_repair', lambda *a: {'recopy_gone': {'candidates': 2, 'changed': 3, 'errors': [],
                                                                         'recopied': ['contacts', 'drafts']}})
    fresh = {'users': {'u@src': {'contacts': blank(False), 'gmail': blank(False)}}, 'verdict': 'IDENTICAL',
             'reasons': [], 'evidence': []}
    monkeypatch.setattr(V, 'run', lambda auth, d, st, users, services, *a: calls.append(services) or fresh)
    got = R.finished_user(None, db, settings, 'u@src', {'contacts': blank(), 'gmail': blank()}, 25,
                          lambda f: f, lambda m: None)
    assert calls and set(calls[0]) == {'contacts', 'gmail'} and got["verdict"] == "IDENTICAL"
    assert db.conn.execute('SELECT state FROM verification_repairs').fetchone()[0] == 'VERIFIED'


def test_a_user_left_only_with_files_edited_in_the_old_workspace_starts_no_repair(db, settings, monkeypatch):
    """infinexcreation.com, 27 Dec 2026: a Sheet edited in the old Workspace after the catch-up is the next catch-up's
    to copy; a repair has nothing to change (lesson 144)."""
    import api_server as api
    R.enable(db)
    store(db)
    with db.write() as conn:
        conn.execute("UPDATE verification_repair_queue SET issue='drive.edited_on_source' WHERE source_user='u@src'")
    monkeypatch.setattr(api.accounts_auth,'list_accounts',lambda:[{'id':9107}])
    monkeypatch.setattr(api,'_account_db_path',lambda aid:settings.db_path)
    monkeypatch.setattr(api.job_queue,'waiting',lambda:[])
    monkeypatch.setattr(api,'_REPAIR_THREADS',{})
    monkeypatch.setattr(api.job_admission,'try_admit',lambda *a:(True,''))
    launches=[]
    monkeypatch.setattr(api,'_start_admitted',lambda *a:launches.append(a) or (True,'started'))
    api._dispatch_verification_repairs()
    assert not launches


def test_a_check_that_finds_only_accepted_differences_starts_no_repair(db, settings, monkeypatch):
    """infinexcreation.com, 26-30 Dec 2026: ten repairs inside a check of one person, 4 to 8 minutes each, changed
    nothing. The background repairs have left these alone since lesson 134 (lesson 215)."""
    R.enable(db)
    ran = []
    monkeypatch.setattr(R, 'reconcile_target_copies', lambda *a: 0)
    monkeypatch.setattr(R, 'scoped_repair', lambda *a, **k: ran.append(a[3]) or {})
    def drive(*diffs):
        return {'drive': {**blank(), 'differences': [{'source': f's{n}', 'target': f't{n}', 'diffs': [d]}
                                                     for n, d in enumerate(diffs)]}}
    accepted = 'one tab more: Google adds it when a copied Form is relinked'
    check = lambda user, per, **k: R.finished_user(None, db, settings, user, per, None, lambda f: f, lambda m: None, **k)  # noqa: E731
    check('u@src', drive(accepted))
    assert ran == []
    check('other@src', drive(accepted, 'modified time not preserved'))      # one more that a repair can change
    assert ran == ['other@src']
    check('u@src', drive(accepted), requested=True)                         # a person asked for it
    assert ran == ['other@src', 'u@src']
