"""Private local filesystem/model proof; no Docker, SSH, PG or real hold release."""
import copy
import fcntl
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
OPS=ROOT/'deploy/ops'
spec=importlib.util.spec_from_file_location('catalog_quiesce',OPS/'catalog_quiesce.py')
q=importlib.util.module_from_spec(spec);spec.loader.exec_module(q)
saved=sys.modules.get('catalog_quiesce');sys.modules['catalog_quiesce']=q
try:
 spec=importlib.util.spec_from_file_location('catalog_handoff',OPS/'catalog_handoff.py')
 h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
finally:
 if saved is None:sys.modules.pop('catalog_quiesce',None)
 else:sys.modules['catalog_quiesce']=saved


def private(path,value):
 body=json.dumps(value,sort_keys=True).encode()if not isinstance(value,bytes)else value
 q.private_write(path,body);return q.sha(body)


def base_plan():
 return {'schema':'zoj-editor-catalog-handoff/v1','approved_phase':'handoff',
  'mutations_approved':True,'release_approved':True,'root_go_reference':'root-independent-coordinated-go',
  'root_proof_sha256':'a'*64,'target_main_sha':'b'*40,'target_backend_main_sha':'b'*40,'operation_nonce':'c'*32,
  'expected_backup_sha256':'1'*64,'expected_backup_bytes':100,
  'expected_database_identity_sha256':'2'*64,'expected_old_stopped_topology_sha256':'3'*64,
  'expected_original_config_sha256':{'editor.env':'4'*64,'release.env':'5'*64},
  'expected_history_tables':{name:{'rows':1,'sha256':'6'*64}for name in q.HISTORY},
  'expected_hold_sha256':'d'*64,'expected_quiesced_journal_sha256':'e'*64,
  'expected_history_manifest_sha256':'f'*64,'post_stop_poll_seconds':1}


def fixture(tmp_path,monkeypatch):
 monkeypatch.setattr(h.time,'sleep',lambda n:None)
 root=tmp_path/'server';(root/'config').mkdir(parents=True);(root/'backups').mkdir()
 q.private_write(root/'config/deploy.lock',b'')
 plan=base_plan();folder=root/'backups'/('catalog-quiesce-'+plan['operation_nonce']);folder.mkdir(mode=0o700)
 saved={}
 for name in ['editor.env','release.env']:
  saved[str(root/'config'/name)]=private(root/'config'/name,b'synthetic-private-value')
  private(folder/name,b'synthetic-private-value')
 manifest={'snapshot':'00000001-00000002-1','blobs_files_read':False,'tables':{}}
 for name,keys in q.HISTORY.items():
  path=folder/(name+'.original-rows.jsonl');row=json.dumps({'key':['fixture']*len(keys),'sha256':'1'*64}).encode()+b'\n'
  digest=private(path,row)
  manifest['tables'][name]={'original_columns':keys+['fixture_value'],'primary_key':keys,
   'rows':1,'path':str(path),'sha256':digest}
 plan['expected_history_manifest_sha256']=private(folder/'original-history-manifest.private.json',manifest)
 dump=b'PGDMPsynthetic-dump-not-a-real-pg-archive';dumpsha=private(folder/'postgres-original.dump',dump)
 rows=[]
 for n,service in enumerate(['api','api-blue','api-green','worker']):
  rows.append({'id':format(n+1,'064x'),'image_id':'sha256:'+'2'*64,'image_ref':'synthetic:old',
   'service':service,'project':'zoj-editor','running':True})
 db={'id':'3'*64,'image_id':'sha256:'+'4'*64,'image_ref':'synthetic:pg','project':'zoj-editor','service':'db','running':True}
 state={'phase':h.TERMINAL_PHASE,'backup_directory':str(folder),'passed':False,
  'automatic_writer_resume':False,'application_or_database_mutation':False,
  'database':db,'containers':rows,'database_preflight':{'postmaster':'same-postmaster'},'config_preimage_sha256':saved,
  'database_backup':{'snapshot':manifest['snapshot'],'path':str(folder/'postgres-original.dump'),'sha256':dumpsha,
   'bytes':len(dump),'toc_verified':True,'blobs_files_read':False,
   'original_history_manifest':str(folder/'original-history-manifest.private.json'),
   'original_history_manifest_sha256':plan['expected_history_manifest_sha256'],
   'tables':{name:{'rows':r['rows'],'sha256':r['sha256']}for name,r in manifest['tables'].items()}}}
 plan.update(expected_backup_sha256=dumpsha,expected_backup_bytes=len(dump),
  expected_history_tables=copy.deepcopy(state['database_backup']['tables']),
  expected_database_identity_sha256=h.identity_sha(db),
  expected_old_stopped_topology_sha256=q.topology_hash([{**r,'running':False}for r in rows]),
  expected_original_config_sha256={Path(k).name:v for k,v in saved.items()})
 plan['expected_quiesced_journal_sha256']=private(folder/'state.private.json',state)
 hold={'operation':'catalog-quiesce','nonce':plan['operation_nonce'],'backup_directory':str(folder),'requires_explicit_root_handoff':True}
 plan['expected_hold_sha256']=private(root/'config/recovery-required',hold)
 class IO(q.LiveIO):
  def __init__(self):
   super().__init__(root,plan,{});self.live_rows=copy.deepcopy(rows);self.live_db=copy.deepcopy(db);self.query_count=0
   for r in self.live_rows:r['running']=False
   self.counts={'read_only':'on','postmaster':'same-postmaster','sha256_probe':q.sha(b'zoj-history-probe'),'clients':0,
    'counts':{'jobs':{'completed':1},'folder_package_exports':{'partial':1},'access_mail_outbox':{'queued':1}}}
  def inventory(self):
   # All live checks must run with the actual existing deployment lock held.
   fd=(root/'config/deploy.lock').open('rb')
   try:
    with pytest.raises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
   finally:fd.close()
   return self.live_rows,self.live_db
  def pg_counts(self):self.query_count+=1;return self.counts
 return IO(),plan,folder


def release(io,plan):
 report={}
 with io.lock():h.release_verified_hold(io,plan,report)
 return report


def test_verified_private_files_and_direct_pg_zero_release_only_the_exact_hold(tmp_path,monkeypatch):
 io,plan,folder=fixture(tmp_path,monkeypatch)
 before={p:p.read_bytes()for p in io.root.rglob('*')if p.is_file()and p.name!='recovery-required'}
 report=release(io,plan)
 assert not(io.root/'config/recovery-required').exists()
 assert report['owned_hold_unlinked']and report['hold_unlink_directory_fsynced']
 assert report['phase']=='owned-hold-released-no-writer-start'and io.query_count==2
 assert all(path.read_bytes()==body for path,body in before.items())
 assert report['target_main_sha']==plan['target_main_sha']


@pytest.mark.parametrize('field,value',[
 ('root_proof_sha256',None),('root_proof_sha256','A'*64),('root_proof_sha256','a'*63),
 ('target_main_sha','a'*39),('target_main_sha','g'*40),('operation_nonce','a'*31),
 ('expected_hold_sha256',None),('expected_quiesced_journal_sha256','a'*65),
 ('expected_history_manifest_sha256','not-a-proof'),('post_stop_poll_seconds',True),
 ('post_stop_poll_seconds',0),('post_stop_poll_seconds',61)])
def test_release_approval_requires_exact_root_proofs_and_target_commit(field,value):
 plan=base_plan();plan[field]=value
 with pytest.raises(q.OpsError):h.validate_plan(plan,'handoff')


def test_default_inspect_cannot_release_or_reuse_handoff_approval():
 plan=json.loads((OPS/'catalog-handoff-plan.json').read_bytes())
 # Inspect authorization remains read-only even after this release's plan advances.
 plan.update(approved_phase='inspect',mutations_approved=False,release_approved=False)
 h.validate_plan(plan,'inspect')
 assert plan['mutations_approved']is False
 with pytest.raises(q.OpsError):h.validate_plan(plan,'handoff')
 plan=base_plan();plan['approved_phase']='inspect'
 with pytest.raises(q.OpsError,match='inspect_mutations'):h.validate_plan(plan,'inspect')


@pytest.mark.parametrize('target',['dump','history_rows','manifest','config','terminal_journal','hold'])
def test_any_changed_backup_config_or_hold_preserves_the_hold(tmp_path,monkeypatch,target):
 io,plan,folder=fixture(tmp_path,monkeypatch)
 path={'dump':folder/'postgres-original.dump','history_rows':folder/'revisions.original-rows.jsonl',
  'manifest':folder/'original-history-manifest.private.json','config':io.root/'config/editor.env',
  'terminal_journal':folder/'state.private.json','hold':io.root/'config/recovery-required'}[target]
 path.write_bytes(path.read_bytes()+b'changed')
 with pytest.raises(q.OpsError):release(io,plan)
 assert(io.root/'config/recovery-required').exists()and io.query_count==0


@pytest.mark.parametrize('target',['database','writer_image','writer_running','writer_removed','job','client'])
def test_changed_live_preimage_or_late_work_cannot_release(tmp_path,monkeypatch,target):
 io,plan,_=fixture(tmp_path,monkeypatch)
 if target=='database':io.live_db['id']='9'*64
 elif target=='writer_image':io.live_rows[0]['image_id']='sha256:'+'8'*64
 elif target=='writer_running':io.live_rows[0]['running']=True
 elif target=='writer_removed':io.live_rows.pop()
 elif target=='job':io.counts['counts']['jobs']['queued']=1
 else:io.counts['clients']=1
 with pytest.raises(q.OpsError):release(io,plan)
 assert(io.root/'config/recovery-required').exists()


def test_replayed_release_cannot_remove_another_marker(tmp_path,monkeypatch):
 io,plan,_=fixture(tmp_path,monkeypatch);release(io,plan)
 with pytest.raises(FileNotFoundError):release(io,plan)
 private(io.root/'config/recovery-required',{'foreign':'marker'})
 with pytest.raises(q.OpsError):release(io,plan)
 assert json.loads((io.root/'config/recovery-required').read_bytes())=={'foreign':'marker'}


def test_symlink_hold_is_never_followed_or_unlinked(tmp_path,monkeypatch):
 io,plan,_=fixture(tmp_path,monkeypatch);hold=io.root/'config/recovery-required';hold.unlink()
 target=tmp_path/'unrelated';private(target,b'foreign');hold.symlink_to(target)
 with pytest.raises(q.OpsError):release(io,plan)
 assert hold.is_symlink()and target.read_bytes()==b'foreign'


def test_renamed_same_byte_hold_inode_during_live_check_is_rejected(tmp_path,monkeypatch):
 io,plan,_=fixture(tmp_path,monkeypatch);original=io.pg_counts;done=False
 def swap():
  nonlocal done
  if not done:
   hold=io.root/'config/recovery-required';body=hold.read_bytes();new=hold.with_name('replacement');private(new,body);new.replace(hold);done=True
  return original()
 io.pg_counts=swap
 with pytest.raises(q.OpsError,match='hold_inode'):release(io,plan)
 assert(io.root/'config/recovery-required').exists()


def test_handoff_workflow_has_separate_inert_branch_and_only_ciphertext_export():
 text=(ROOT/'.github/workflows/catalog-handoff.yml').read_text()
 assert 'branches: [ops/catalog-handoff-20261205]'in text
 assert 'editor-backend-production'in text and 'persist-credentials: false'in text
 assert 'openssl cms -encrypt'in text and '/handoff.cms'in text
 assert 'inspect|handoff'in text and 'catalog_handoff.py'in text
 assert not any(x in text for x in ['sudo ','docker start','compose up','SIGUSR2'])
 # Existing quiescence remains an independent inspect-only approval.
 plan=json.loads((OPS/'catalog-quiesce-plan.json').read_bytes())
 assert plan['approved_phase']=='inspect'and plan['mutations_approved']is False


def inspect_plan(plan):
 plan=copy.deepcopy(plan);plan.update(approved_phase='inspect',mutations_approved=False,release_approved=False)
 return plan


def test_full_inspection_checks_actual_owned_files_pg_and_topology_without_unlink(tmp_path,monkeypatch):
 io,plan,_=fixture(tmp_path,monkeypatch);plan=inspect_plan(plan);io.plan=plan
 before={p:p.read_bytes()for p in io.root.rglob('*')if p.is_file()}
 def forbidden(*args,**kwargs):raise AssertionError('inspection must not unlink any file')
 monkeypatch.setattr(h.os,'unlink',forbidden)
 report={}
 with io.lock():h.inspect_verified_hold(io,plan,report)
 assert report['phase']=='inspected-owned-hold-retained-no-release'and report['hold_retained']
 assert report['release_approved']is False and report['actual_hold_sha256']==plan['expected_hold_sha256']
 assert report['actual_quiesced_journal_sha256']==plan['expected_quiesced_journal_sha256']
 assert report['live_checks']['all_old_writers_stopped']and io.query_count==2
 assert all(p.read_bytes()==body for p,body in before.items())


@pytest.mark.parametrize('field',['expected_backup_sha256','expected_database_identity_sha256',
 'expected_old_stopped_topology_sha256','expected_backup_bytes','expected_original_config_sha256','expected_history_tables'])
def test_independent_actual_plan_pins_reject_changed_evidence_without_hold_release(tmp_path,monkeypatch,field):
 io,plan,_=fixture(tmp_path,monkeypatch)
 if field=='expected_backup_bytes':plan[field]+=1
 elif field=='expected_original_config_sha256':plan[field]['editor.env']='0'*64
 elif field=='expected_history_tables':plan[field]['jobs']['sha256']='0'*64
 else:plan[field]='0'*64
 with pytest.raises(q.OpsError):release(io,plan)
 assert(io.root/'config/recovery-required').exists()


def test_inspection_plan_cannot_call_release_even_when_all_evidence_would_pass(tmp_path,monkeypatch):
 io,plan,_=fixture(tmp_path,monkeypatch);plan=inspect_plan(plan);io.plan=plan
 with pytest.raises(q.OpsError,match='phase_not_approved'):
  with io.lock():h.release_verified_hold(io,plan,{})
 assert(io.root/'config/recovery-required').exists()and io.query_count==0


def test_target_backend_main_alias_cannot_drift_from_frozen_target():
 plan=base_plan();plan['target_backend_main_sha']='9'*40
 with pytest.raises(q.OpsError,match='target_backend_main_sha_differs'):h.validate_plan(plan,'handoff')
