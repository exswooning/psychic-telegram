from types import SimpleNamespace

import pytest
import repair
import verification_repairs as R


def test_unread_only_difference_is_eligible_but_content_damage_is_not(monkeypatch):
    import gmail_engine
    changed=[]
    class Mail:
        def __init__(self,labels):self.labels=labels
        def users(self):return self
        def messages(self):return self
        def get(self,**kw):return SimpleNamespace(execute=lambda:{'labelIds':self.labels,'raw':'TWVzc2FnZS1JRDogPG9uZUBleGFtcGxlPlxyXG5cclxuYm9keQ=='})
        def batchModify(self,**kw):
            def apply():
                changed.append(kw['body']);self.labels=list((set(self.labels)|set(kw['body']['addLabelIds']))-set(kw['body']['removeLabelIds']))
            return SimpleNamespace(execute=apply)
    gm=SimpleNamespace(src=Mail(['UNREAD']),tgt=Mail([]),sync_labels=lambda:None,
                       _retry=lambda fn,**kw:fn(),_map_label_ids=lambda labels:labels,
                       limiter=SimpleNamespace(acquire=lambda:None))
    monkeypatch.setattr(gmail_engine,'GmailMigrator',lambda *a:gm)
    monkeypatch.setattr(repair,'_claim_label_attempt',lambda *a:True)
    import finding_repairs
    monkeypatch.setattr(finding_repairs,'record',lambda *a,**kw:None)
    db=SimpleNamespace(get_target_id=lambda *a:'tid',resolve_identity=lambda u:'u@target',get_label_map=lambda u:{})
    item={'source':'sid','target':'tid','diffs':['labels missing on the target: UNREAD','unread state differs']}
    report={'users':{'u@source':{'gmail':{'differences':[item]}}}}
    result=repair.repair_verified_gmail_labels(None,db,SimpleNamespace(dry_run=False),report,apply=True)
    assert result['changed']==1 and changed[0]['addLabelIds']==['UNREAD']
    item['diffs'].append('message differs: body differs')
    assert repair.repair_verified_gmail_labels(None,db,SimpleNamespace(dry_run=False),report,apply=True)['candidates']==0


def setup_native(monkeypatch, mapping='tid', diffs=None, same_id=False):
    import link_rewrite
    import domain_guard
    monkeypatch.setattr(domain_guard,'source_domains',lambda:set())
    calls=[]
    mime='application/vnd.google-apps.document'
    def drive():return SimpleNamespace(files=lambda:SimpleNamespace(get=lambda **kw:SimpleNamespace(execute=lambda:{'id':kw['fileId'],'mimeType':mime})))
    auth=SimpleNamespace(source_drive=lambda u:drive(),target_drive=lambda u:drive(),api=lambda side,kind,user:calls.append((side,kind,user)) or 'target-api')
    db=SimpleNamespace(get_target_id=lambda *a:mapping,resolve_identity=lambda u:'u@target',target_for_source_id=lambda sid:'mapped',
        conn=SimpleNamespace(execute=lambda *a:SimpleNamespace(fetchone=lambda:None)))      # no shared drive on record
    def rewrite(kind,api,tid,lookup,**kw):calls.append((api,tid,kw['apply']));return 1
    monkeypatch.setattr(link_rewrite,'rewrite_native',rewrite)
    item={'source':'sid','target':'sid' if same_id else 'tid','diffs':diffs or ['links inside still point at the source (1 rewrite(s) due)']}
    report={'users':{'u@source':{'drive':{'differences':[item]}}}}
    return auth,db,report,calls


def test_native_link_repair_only_writes_exact_mapped_target(monkeypatch):
    auth,db,report,calls=setup_native(monkeypatch)
    r=repair.repair_verified_native_links(auth,db,SimpleNamespace(dry_run=False),report,apply=True)
    assert r['changed']==1 and r['errors']==[]
    assert calls==[('target','docs','u@target'),('target-api','tid',True)]


@pytest.mark.parametrize('edited',[None,'2027-01-02T03:00:00.000Z'])
def test_a_link_put_right_where_somebody_works_is_not_taken_for_their_edit(monkeypatch,edited):
    """Nor does it hide an edit they had made before: that one keeps its time, and Bitport's own write gives the file its old one."""
    import account_in_use
    auth,db,report,_=setup_native(monkeypatch)
    wrote,times,files=[],[],auth.target_drive('u').files()
    files.update=lambda **kw:SimpleNamespace(execute=lambda:times.append(kw['body']['modifiedTime']))
    auth.target_drive=lambda u:SimpleNamespace(files=lambda:files)
    monkeypatch.setattr(account_in_use,'copy_edited',lambda *a,**kw:edited)
    monkeypatch.setattr(account_in_use,'content_written',lambda db,user,sid:wrote.append(sid))
    db.last_synced_modified_time=lambda *a:'2026-12-01T00:00:00.000Z'
    r=repair.repair_verified_native_links(auth,db,SimpleNamespace(dry_run=False,keep_deletions=True,max_retries=0),report,apply=True)
    assert r['changed']==1 and r['errors']==[]
    assert (wrote,times)==(([],[edited]) if edited else (['sid'],['2026-12-01T00:00:00.000Z']))


@pytest.mark.parametrize('kind',['mapping','content','same-id','dry-run'])
def test_native_link_repair_refuses_unsafe_scope(monkeypatch,kind):
    auth,db,report,calls=setup_native(monkeypatch,mapping='other' if kind=='mapping' else 'tid',
        diffs=['content differs when exported (1 -> 2 bytes)'] if kind=='content' else None,same_id=kind=='same-id')
    r=repair.repair_verified_native_links(auth,db,SimpleNamespace(dry_run=kind=='dry-run'),report,apply=True)
    assert r['changed']==0 and not calls


def test_native_link_repair_never_targets_a_source_domain(monkeypatch):
    auth,db,report,calls=setup_native(monkeypatch)
    r=repair.repair_verified_native_links(auth,db,SimpleNamespace(dry_run=False,source_domain='target'),report,apply=True)
    assert r['changed']==0 and r['errors'] and not calls


def test_new_capability_revisits_only_eligible_terminal_findings_once(db,monkeypatch):
    import verify_sample as V
    R.enable(db)
    r=V.Verifier._blank();r.update(checked=1)
    r['differences']=[{'source':'sid','target':'tid','diffs':['unread state differs']}]
    V.save_user_results(db,{'users':{'u@source':{'gmail':r}}})
    monkeypatch.setattr(R,'REPAIR_CAPABILITY_VERSION',1)
    old=R._key(db,'u@source');R._finish(db,'u@source',[old],'NEEDS_ATTENTION','unsupported')
    assert R.due_users(db)==[]
    monkeypatch.setattr(R,'REPAIR_CAPABILITY_VERSION',2)
    assert R.due_users(db)==['u@source']
    current=R._key(db,'u@source');R._finish(db,'u@source',[current],'NEEDS_ATTENTION','still unresolved')
    assert R.due_users(db)==[]


def test_capability_upgrade_revisits_new_native_content_inspection(monkeypatch):
    rows=[{'service':'drive','differences':[{'diffs':['content differs when exported (1 -> 2 bytes)']}]}]
    monkeypatch.setattr(R,'REPAIR_CAPABILITY_VERSION',1);before=R.fingerprint(rows)
    monkeypatch.setattr(R,'REPAIR_CAPABILITY_VERSION',2)
    assert R.fingerprint(rows)!=before
    # Chat content has no new repair handler and must not be retried on upgrade.
    rows[0]["service"]="chat"
    before=R.fingerprint(rows)
    monkeypatch.setattr(R,"REPAIR_CAPABILITY_VERSION",3)
    assert R.fingerprint(rows)==before


def test_inspection_failure_is_error_instead_of_unsupported_noop(db,settings,monkeypatch):
    R.enable(db, operator=True)
    import verify_sample as V
    r=V.Verifier._blank();r.update(checked=1)
    r['differences']=[{'source':'sid','target':'tid','diffs':['unread state differs']}]
    monkeypatch.setattr(R,'scoped_repair',lambda *args:{'gmail_labels':{'candidates':0,'errors':['API unavailable']}})
    monkeypatch.setattr(V,'run',lambda *args:pytest.fail('failed inspection must not trigger another full scan'))
    R.finished_user(None,db,settings,'u@source',{'gmail':r},None,lambda f:f,lambda m:None)
    row=db.conn.execute('SELECT state,summary FROM verification_repairs').fetchone()
    assert row['state']=='ERROR' and 'API unavailable' in row['summary']


def test_label_repair_holds_if_message_body_changed_since_verification(auth, db, settings, identity, monkeypatch):
    import base64
    from tests.conftest import SRC_USER, TGT_USER
    original = b'Message-ID: <one@example>\r\n\r\nsource body'
    changed = b'Message-ID: <one@example>\r\n\r\ntarget edit'
    sid = auth.source_gmail(SRC_USER).add_message(original, ['UNREAD'])
    tid = auth.target_gmail(TGT_USER).add_message(changed, [])
    db.record_mapping(SRC_USER, sid, tid, 'message')
    report = {'users': {SRC_USER: {'gmail': {'differences': [{'source': sid, 'target': tid,
                'diffs': ['unread state differs']}]}}}}
    result = repair.repair_verified_gmail_labels(auth, db, settings, report, apply=True)
    assert result['changed'] == 0 and 'content differs' in str(result['errors'])
    assert auth.target_gmail(TGT_USER).call_count('messages.batchModify') == 0


def test_label_repair_accepts_a_link_to_any_genuine_copy_of_a_shared_file(auth, db, settings, identity):
    """One source file shared with many users has a copy per user; the engine wrote the link to the copy it had, and
    the repair must not predict another one (a. -> b., 19 Nov 2026: every such label repair was held)."""
    from tests.conftest import SRC_USER, TGT_USER
    SRC_FILE = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    COPY_A, COPY_B = "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654", "1QwErTyUiOpAsDfGhJkLzXcVbNm123456"
    db.record_mapping(SRC_USER, SRC_FILE, COPY_A, 'file')
    db.record_mapping("other@" + SRC_USER.split("@")[1], SRC_FILE, COPY_B, 'file')
    settings.rewrite_drive_links = True
    link = lambda i: f"Message-ID: <l@example>\r\n\r\nsee https://drive.google.com/file/d/{i}/view\r\n".encode()
    sid = auth.source_gmail(SRC_USER).add_message(link(SRC_FILE), ['UNREAD'])
    tid = auth.target_gmail(TGT_USER).add_message(link(COPY_B), [])       # names the OTHER user's copy
    db.record_mapping(SRC_USER, sid, tid, 'message')
    report = {'users': {SRC_USER: {'gmail': {'differences': [{'source': sid, 'target': tid, 'diffs': ['unread state differs']}]}}}}
    result = repair.repair_verified_gmail_labels(auth, db, settings, report, apply=True)
    assert 'content differs' not in str(result['errors']), result


def test_label_repair_converges_when_gmail_puts_primary_back(monkeypatch):
    """Gmail re-adds CATEGORY_PERSONAL to DMS mail the moment it is removed; the verifier reads Primary as no
    category, so the repair must neither remove it nor fail its own read-back over it (a. -> b., 8 Dec 2026)."""
    import gmail_engine
    changed = []

    class Mail:
        def __init__(self, labels, sticky=()):
            self.labels, self.sticky = labels, set(sticky)
        def users(self): return self
        def messages(self): return self
        def get(self, **kw):
            return SimpleNamespace(execute=lambda: {'labelIds': list(self.labels),
                                                    'raw': 'TWVzc2FnZS1JRDogPG9uZUBleGFtcGxlPlxyXG5cclxuYm9keQ=='})
        def batchModify(self, **kw):
            def apply():
                changed.append(kw['body'])
                self.labels = list((set(self.labels) | set(kw['body']['addLabelIds']))
                                   - set(kw['body']['removeLabelIds']) | self.sticky)
            return SimpleNamespace(execute=apply)
    gm = SimpleNamespace(src=Mail(['INBOX']), tgt=Mail(['INBOX', 'IMPORTANT', 'CATEGORY_PERSONAL'],
                                                       sticky=['CATEGORY_PERSONAL']),
                         sync_labels=lambda: None, _retry=lambda fn, **kw: fn(),
                         _map_label_ids=lambda labels: labels, limiter=SimpleNamespace(acquire=lambda: None))
    monkeypatch.setattr(gmail_engine, 'GmailMigrator', lambda *a: gm)
    monkeypatch.setattr(repair, '_claim_label_attempt', lambda *a: True)
    import finding_repairs
    monkeypatch.setattr(finding_repairs, 'record', lambda *a, **kw: None)
    db = SimpleNamespace(get_target_id=lambda *a: 'tid', resolve_identity=lambda u: 'u@target',
                         get_label_map=lambda u: {})
    item = {'source': 'sid', 'target': 'tid', 'diffs': ["labels added on the target: ['IMPORTANT']"]}
    result = repair.repair_verified_gmail_labels(None, db, SimpleNamespace(dry_run=False),
                                                 {'users': {'u@source': {'gmail': {'differences': [item]}}}}, apply=True)
    assert result['errors'] == [] and result['changed'] == 1
    assert changed == [{'ids': ['tid'], 'addLabelIds': [], 'removeLabelIds': ['IMPORTANT']}]


def test_label_repair_reads_no_whole_message_when_the_pair_has_a_content_proof(monkeypatch, tmp_path):
    """Gmail cannot change a message after it is written: a pair the reconcile proved needs only its labels read.
    Reading both whole messages again cost ~50 s each on mail with attachments (a. -> b., 9 Dec 2026)."""
    import gmail_engine, json
    from db import MigrationDB
    reads = []

    class Mail:
        def __init__(self, labels): self.labels = labels
        def users(self): return self
        def messages(self): return self
        def get(self, **kw):
            reads.append(kw["format"])
            return SimpleNamespace(execute=lambda: {"labelIds": list(self.labels), "raw": "TWVzc2FnZQ=="})
        def batchModify(self, **kw):
            def apply():
                self.labels = list((set(self.labels) | set(kw["body"]["addLabelIds"])) - set(kw["body"]["removeLabelIds"]))
            return SimpleNamespace(execute=apply)
    gm = SimpleNamespace(src=Mail(["INBOX"]), tgt=Mail(["INBOX", "IMPORTANT"]), sync_labels=lambda: None,
                         _retry=lambda fn, **kw: fn(), _map_label_ids=lambda labels: labels,
                         limiter=SimpleNamespace(acquire=lambda: None))
    monkeypatch.setattr(gmail_engine, "GmailMigrator", lambda *a: gm)
    db = MigrationDB(str(tmp_path / "l.db"))
    db.adopt_message_mapping("u@source", "sid", "tid")
    monkeypatch.setattr(db, "resolve_identity", lambda u: "u@target")
    with db.write() as c:
        c.execute("CREATE TABLE IF NOT EXISTS migration_item_receipts (source_user TEXT, service TEXT, source_id TEXT, "
                  "target_id TEXT, verified_at TEXT, status TEXT, evidence TEXT)")
        c.execute("INSERT INTO migration_item_receipts VALUES ('u@source','gmail','sid','tid','2026-12-09T05:00:00Z',"
                  "'NEEDS_RECHECK',?)", (json.dumps({"contentProven": True, "labelDifferences": ["x"]}),))
    item = {"source": "sid", "target": "tid", "diffs": ["labels added on the target: ['IMPORTANT']"]}
    result = repair.repair_verified_gmail_labels(None, db, SimpleNamespace(dry_run=False),
                                                 {"users": {"u@source": {"gmail": {"differences": [item]}}}}, apply=True)
    assert result["errors"] == [] and result["changed"] == 1, result
    assert "raw" not in reads, reads
    assert gm.tgt.labels == ["INBOX"]


def test_label_repair_reads_the_label_list_once_per_user_not_per_message(monkeypatch):
    """sync_labels lists both mailboxes' labels: per message it was most of the repair's cost (a. -> b., 9 Dec 2026)."""
    import gmail_engine
    syncs = []

    class Mail:
        def __init__(self, labels): self.labels = labels
        def users(self): return self
        def messages(self): return self
        def get(self, **kw):
            return SimpleNamespace(execute=lambda: {'labelIds': list(self.labels),
                                                    'raw': 'TWVzc2FnZS1JRDogPG9uZUBleGFtcGxlPlxyXG5cclxuYm9keQ=='})
        def batchModify(self, **kw):
            def apply():
                self.labels = list((set(self.labels) | set(kw['body']['addLabelIds'])) - set(kw['body']['removeLabelIds']))
            return SimpleNamespace(execute=apply)
    boxes = {}

    def migrator(*a):
        tgt = Mail(['INBOX', 'IMPORTANT'])
        return SimpleNamespace(src=Mail(['INBOX']), tgt=tgt, sync_labels=lambda: syncs.append(1),
                               _retry=lambda fn, **kw: fn(), _map_label_ids=lambda labels: labels,
                               limiter=SimpleNamespace(acquire=lambda: None))
    monkeypatch.setattr(gmail_engine, 'GmailMigrator', migrator)
    monkeypatch.setattr(repair, '_claim_label_attempt', lambda *a: True)
    import finding_repairs
    monkeypatch.setattr(finding_repairs, 'record', lambda *a, **kw: None)
    db = SimpleNamespace(get_target_id=lambda u, s, t: 't' + s, resolve_identity=lambda u: 'u@target',
                         get_label_map=lambda u: {})
    items = [{'source': f's{i}', 'target': f'ts{i}', 'diffs': ["labels added on the target: ['IMPORTANT']"]}
             for i in range(5)]
    repair.repair_verified_gmail_labels(None, db, SimpleNamespace(dry_run=False),
                                        {'users': {'u@source': {'gmail': {'differences': items}}}}, apply=True)
    assert len(syncs) == 1


def test_label_repair_stops_between_messages_when_stop_is_asked(monkeypatch):
    """Lessons 15 and 27: the automatic verify's label repair ignored Stop until it was killed."""
    import resilience
    from verify_sample import VerificationCancelled
    monkeypatch.setattr(resilience, 'shutdown_requested', lambda: True)
    touched = []
    db = SimpleNamespace(get_target_id=lambda *a: touched.append(a) or 't')
    items = [{'source': 's1', 'target': 't', 'diffs': ["labels added on the target: ['IMPORTANT']"]}]
    with pytest.raises(VerificationCancelled):
        repair.repair_verified_gmail_labels(None, db, SimpleNamespace(dry_run=False),
                                            {'users': {'u@source': {'gmail': {'differences': items}}}}, apply=True)
    assert touched == []


def test_a_sheet_finding_tried_before_lesson_149_gets_one_more_attempt(db):
    """infinex, 27 Dec 2026: the repair learned to rewrite a re-imported Sheet's merges and cell formats (lesson 149),
    but a finding it had already tried kept its old key, so the run said "unchanged findings already handled" and the
    new fix never reached it (lesson 150). Tried at 11, it gets one attempt at the current version, and only one."""
    import verify_sample as V
    R.enable(db)
    r = V.Verifier._blank(); r.update(checked=1)
    r["differences"] = [{"source": "sid", "target": "tid",
                         "diffs": ["native Sheet cell content/style differs in 'Operation Cost '!A1:Z384"]}]
    V.save_user_results(db, {"users": {"u@source": {"drive": r}}})
    current = R.REPAIR_CAPABILITY_VERSION
    R.REPAIR_CAPABILITY_VERSION = 11
    try:
        tried = R._key(db, "u@source", {"drive"})
    finally:
        R.REPAIR_CAPABILITY_VERSION = current
    R._finish(db, "u@source", [tried], "NEEDS_ATTENTION", "no fix for it yet")
    key = R._key(db, "u@source", {"drive"})
    assert R._claim(db, "u@source", key, requested=True)
    R._finish(db, "u@source", [key], "NEEDS_ATTENTION", "still differs")
    assert not R._claim(db, "u@source", key, requested=True)
